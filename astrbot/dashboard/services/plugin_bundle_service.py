"""Install, configure and roll back plugin bundles described by JSON manifests."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import ssl
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any, Literal
from urllib.parse import urljoin, urlsplit

import aiohttp
import certifi
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version
from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator

from astrbot.core import logger
from astrbot.core.repository import normalize_repository_url
from astrbot.core.star.star import StarMetadata
from astrbot.core.storage import sp

from .config_service import ConfigFileService, validate_config
from .plugin_service import PluginService, PluginServiceError

INSTALLED_BUNDLES_KEY = "plugin_bundles"
BUNDLE_SOURCES_KEY = "plugin_bundle_sources"
BUNDLE_DOCUMENT_MAX_BYTES = 1024 * 1024
BUNDLE_REQUEST_TIMEOUT_SECONDS = 30
BUNDLE_INSPECTION_CONCURRENCY = 3
GITHUB_HOSTS = {"github.com", "raw.githubusercontent.com", "gist.githubusercontent.com"}


class BundlePlugin(BaseModel):
    """One plugin of a bundle and the configuration values the bundle sets."""

    name: str = Field(min_length=1)
    repo: str | None = None
    market_plugin_id: str | None = None
    registry_url: str | None = None
    version: str = ""
    required: bool = True
    config: dict[str, Any] = Field(default_factory=dict)

    @field_validator("version")
    @classmethod
    def _check_version(cls, value: str) -> str:
        try:
            SpecifierSet(value)
        except InvalidSpecifier as exc:
            raise ValueError("must be a PEP 440 range, e.g. >=1.2,<2") from exc
        return value

    @model_validator(mode="after")
    def _check_source(self) -> BundlePlugin:
        if bool(self.repo) == bool(self.market_plugin_id):
            raise ValueError("exactly one of repo and market_plugin_id is required")
        return self


class BundleManifest(BaseModel):
    """A plugin bundle manifest."""

    schema_version: Literal[1]
    id: str = Field(pattern=r"^[A-Za-z0-9_.-]+/astrbot_bundle_[A-Za-z0-9_]+$")
    display_name: str = ""
    description: str = ""
    version: str = ""
    author: str = ""
    plugins: list[BundlePlugin] = Field(min_length=1, max_length=50)

    @field_validator("plugins")
    @classmethod
    def _check_unique(cls, value: list[BundlePlugin]) -> list[BundlePlugin]:
        if len({plugin.name for plugin in value}) != len(value):
            raise ValueError("plugin names must be unique")
        return value


class BundleIndexEntry(BaseModel):
    """A bundle listed by a bundle source."""

    id: str
    url: str
    display_name: str = ""
    description: str = ""
    version: str = ""
    author: str = ""


class BundleIndex(BaseModel):
    """The document served by a bundle source."""

    schema_version: Literal[1]
    bundles: list[BundleIndexEntry]


def _satisfies(version: str | None, specifier: str) -> bool:
    if not specifier:
        return True
    try:
        return SpecifierSet(specifier).contains(
            Version(version or ""), prereleases=True
        )
    except InvalidVersion:
        return False


def _iter_patch(
    patch: dict[str, Any],
    schema: dict[str, Any] | None,
    prefix: tuple[str, ...] = (),
) -> Iterator[tuple[tuple[str, ...], Any, bool]]:
    """Split a partial configuration into the individual values it sets.

    Args:
        patch: Partial configuration from a manifest.
        schema: Plugin configuration schema at this level, or None when the
            plugin is not installed yet and its schema is unknown.
        prefix: Keys leading to this level.

    Yields:
        The key path, the value, and whether the installed plugin accepts it.
        Files cannot be shipped in a manifest, so file items are not accepted.
    """
    for key, value in patch.items():
        path = (*prefix, key)
        meta = schema.get(key) if schema is not None else None
        nested = isinstance(value, dict) and (
            schema is None or (meta or {}).get("type") == "object"
        )
        if nested:
            items = (meta or {}).get("items", {}) if schema is not None else None
            yield from _iter_patch(value, items, path)
        else:
            yield path, value, meta is not None and meta.get("type") != "file"


def _get_path(config: dict[str, Any], path: list[str] | tuple[str, ...]) -> Any:
    current: Any = config
    for key in path:
        if not isinstance(current, dict):
            return None
        current = current.get(key)
    return current


def _set_path(
    config: dict[str, Any], path: list[str] | tuple[str, ...], value: Any
) -> None:
    for key in path[:-1]:
        if not isinstance(config.get(key), dict):
            config[key] = {}
        config = config[key]
    config[path[-1]] = copy.deepcopy(value)


class PluginBundleService:
    """Manage plugin bundles on top of the regular plugin and config services."""

    def __init__(self, plugins: PluginService, config_files: ConfigFileService) -> None:
        self.plugins = plugins
        self.config_files = config_files
        self._lock = asyncio.Lock()

    async def list_installed(self) -> list[dict[str, Any]]:
        """Return the records of all installed bundles."""
        return list((await self._records()).values())

    async def list_sources(self) -> list[dict[str, str]]:
        """Return the configured bundle sources."""
        sources = await sp.global_get(BUNDLE_SOURCES_KEY, [])
        return sources if isinstance(sources, list) else []

    async def add_source(self, data: dict[str, Any]) -> dict[str, Any]:
        """Add a bundle source, or rename the source with the same URL.

        Args:
            data: The source `url` and an optional display `name`.

        Returns:
            All configured sources.

        Raises:
            PluginServiceError: If the URL is not an HTTPS URL.
        """
        self.plugins._ensure_not_demo()
        url = self._require_https(data.get("url"))
        name = str(data.get("name") or "").strip() or urlsplit(url).netloc
        async with self._lock:
            sources = [item for item in await self.list_sources() if item["url"] != url]
            sources.append({"name": name, "url": url})
            await sp.global_put(BUNDLE_SOURCES_KEY, sources)
        return {"sources": sources}

    async def remove_source(self, url: str) -> dict[str, Any]:
        """Remove a bundle source.

        Args:
            url: URL of the source.

        Returns:
            The remaining sources.
        """
        self.plugins._ensure_not_demo()
        async with self._lock:
            sources = [item for item in await self.list_sources() if item["url"] != url]
            await sp.global_put(BUNDLE_SOURCES_KEY, sources)
        return {"sources": sources}

    async def list_market(self, proxy: str | None = None) -> dict[str, Any]:
        """Collect the bundles offered by every configured source.

        Args:
            proxy: Optional GitHub mirror prefix.

        Returns:
            The offered bundles, and an error message for each unreachable source.
        """

        async def fetch(source: dict[str, str]) -> BundleIndex | PluginServiceError:
            try:
                document, _ = await self._fetch(source["url"], BundleIndex, proxy)
                return document
            except PluginServiceError as exc:
                return exc

        sources = await self.list_sources()
        bundles, errors = [], []
        for source, result in zip(
            sources, await asyncio.gather(*map(fetch, sources)), strict=True
        ):
            if isinstance(result, PluginServiceError):
                errors.append({"source": source, "message": result.public_message})
                continue
            bundles.extend(
                {
                    **entry.model_dump(),
                    "url": urljoin(source["url"], entry.url),
                    "source": source,
                }
                for entry in result.bundles
            )
        return {"bundles": bundles, "errors": errors}

    async def preview(self, data: dict[str, Any]) -> dict[str, Any]:
        """Describe what installing a bundle would change, without changing it.

        Args:
            data: The manifest `url` and an optional GitHub mirror `proxy`.

        Returns:
            Bundle metadata, the manifest digest to confirm on installation, and
            the planned action and configuration changes for each plugin.

        Raises:
            PluginServiceError: If the manifest cannot be fetched or is invalid.
        """
        self.plugins._ensure_not_demo()
        url = self._require_https(data.get("url"))
        manifest, digest = await self._fetch(url, BundleManifest, data.get("proxy"))
        plan = await self._plan(manifest, data.get("proxy"))
        previous = (await self._records()).get(manifest.id)
        return {
            **manifest.model_dump(exclude={"plugins"}),
            "url": url,
            "digest": digest,
            "installed_version": previous["version"] if previous else None,
            "installable": not any(
                item["required"] and item["action"] == "blocked" for item in plan
            ),
            "plugins": plan,
        }

    async def install(self, data: dict[str, Any]) -> dict[str, Any]:
        """Install the plugins of a previewed bundle and merge its configuration.

        Plugins are installed in manifest order before any configuration is
        written. If a required plugin fails, configuration written by this call is
        restored and plugins it installed are removed. Plugin updates are kept.

        Args:
            data: The manifest `url`, the `digest` shown in the preview, and an
                optional GitHub mirror `proxy`.

        Returns:
            The stored bundle record and the outcome for each plugin.

        Raises:
            PluginServiceError: If the manifest changed since the preview, or a
                required plugin cannot be installed or configured.
        """
        self.plugins._ensure_not_demo()
        url = self._require_https(data.get("url"))
        proxy = data.get("proxy")
        async with self._lock:
            manifest, digest = await self._fetch(url, BundleManifest, proxy)
            if digest != data.get("digest"):
                raise PluginServiceError(
                    "The bundle manifest changed after the preview.",
                    public_message="套装清单在预览后已发生变化，请重新预览。",
                )
            plan = await self._plan(manifest, proxy)
            blocked = [
                f"{item['name']}: {item['reason']}"
                for item in plan
                if item["required"] and item["action"] == "blocked"
            ]
            if blocked:
                raise PluginServiceError("必需插件无法安装：" + "；".join(blocked))

            results: dict[str, dict[str, Any]] = {}
            ready: list[BundlePlugin] = []
            added: list[str] = []
            entries: list[dict[str, Any]] = []
            current = ""
            try:
                for spec, item in zip(manifest.plugins, plan, strict=True):
                    current = spec.name
                    result = results[spec.name] = {
                        "name": spec.name,
                        "action": item["action"],
                        "error": item["reason"],
                        "ignored": [],
                    }
                    if item["action"] == "blocked":
                        continue
                    try:
                        if item["action"] == "install":
                            added.append(spec.name)
                        if item["action"] != "keep":
                            await self.plugins.install_plugin(
                                self._install_payload(spec, proxy)
                            )
                            self._verify_installed(spec)
                        ready.append(spec)
                    except Exception as exc:
                        if spec.required:
                            raise
                        logger.warning(
                            "Optional bundle plugin %s failed to install: %s",
                            spec.name,
                            exc,
                        )
                        result["error"] = self._public_message(exc)
                        if spec.name in added:
                            await self._roll_back([], [spec.name])
                            added.remove(spec.name)

                for spec in ready:
                    current = spec.name
                    entry = {
                        "name": spec.name,
                        "installed": spec.name in added,
                        "changes": [],
                    }
                    entries.append(entry)
                    try:
                        merged, entry["changes"], results[spec.name]["ignored"] = (
                            self._merge(spec)
                        )
                        if any(
                            change["old"] != change["new"]
                            for change in entry["changes"]
                        ):
                            await self.config_files.save_plugin_configs(
                                merged, spec.name
                            )
                    except Exception as exc:
                        if spec.required:
                            raise
                        logger.warning(
                            "Optional bundle plugin %s failed to configure: %s",
                            spec.name,
                            exc,
                        )
                        results[spec.name]["error"] = self._public_message(exc)
                        await self._roll_back([entry], [])
                        entry["changes"] = []
            except Exception as exc:
                logger.error(
                    "Installing bundle %s failed at plugin %s; rolling back.",
                    manifest.id,
                    current,
                    exc_info=True,
                )
                await self._roll_back(entries, added)
                raise PluginServiceError(
                    f"Bundle {manifest.id} failed at plugin {current}: {exc}",
                    public_message=(
                        f"插件 {current} 安装或配置失败，已撤销本次新装的插件和配置改动："
                        f"{self._public_message(exc)}"
                    ),
                ) from exc

            records = await self._records()
            record = {
                **manifest.model_dump(exclude={"plugins", "schema_version"}),
                "url": url,
                "installed_at": datetime.now(UTC).isoformat(),
                "plugins": self._merge_entries(records.get(manifest.id), entries),
            }
            records[manifest.id] = record
            await sp.global_put(INSTALLED_BUNDLES_KEY, records)
            return {"bundle": record, "results": list(results.values())}

    async def uninstall(self, data: dict[str, Any]) -> dict[str, Any]:
        """Undo a bundle's configuration changes and optionally remove its plugins.

        A value is restored only while it still equals what the bundle set, so
        later edits by the user or another bundle are kept.

        Args:
            data: The `bundle_id`, and `remove_plugins` to also uninstall plugins
                that this bundle installed and no other bundle uses.

        Returns:
            The outcome for each plugin. Plugins with an error stay in the bundle
            record so that uninstalling can be retried.

        Raises:
            PluginServiceError: If the bundle is not installed.
        """
        self.plugins._ensure_not_demo()
        bundle_id = str(data.get("bundle_id") or "")
        async with self._lock:
            records = await self._records()
            record = records.pop(bundle_id, None)
            if record is None:
                raise PluginServiceError("套装未安装。")

            results = []
            failed = []
            # Dependents follow their providers in a manifest, so go backwards.
            for entry in reversed(record["plugins"]):
                name = entry["name"]
                others = [
                    other
                    for item in records.values()
                    for other in item["plugins"]
                    if other["name"] == name
                ]
                result = {
                    "name": name,
                    "restored": [],
                    "kept": [],
                    "removed": False,
                    "error": None,
                }
                results.append(result)
                try:
                    result["restored"], result["kept"] = await self._restore(
                        entry,
                        [change for other in others for change in other["changes"]],
                    )
                    if entry["installed"] and others:
                        others[0]["installed"] = True
                    elif entry["installed"] and data.get("remove_plugins"):
                        result["removed"] = await self._remove_plugin(name)
                except Exception as exc:
                    logger.warning(
                        "Failed to undo bundle %s for plugin %s",
                        bundle_id,
                        name,
                        exc_info=True,
                    )
                    result["error"] = self._public_message(exc)
                    failed.insert(0, entry)
            if failed:
                records[bundle_id] = {**record, "plugins": failed}
            await sp.global_put(INSTALLED_BUNDLES_KEY, records)
            return {"results": results}

    @staticmethod
    async def _records() -> dict[str, dict[str, Any]]:
        records = await sp.global_get(INSTALLED_BUNDLES_KEY, {})
        return copy.deepcopy(records) if isinstance(records, dict) else {}

    @staticmethod
    def _public_message(exc: Exception) -> str:
        return getattr(exc, "public_message", None) or str(exc) or type(exc).__name__

    @staticmethod
    def _require_https(value: object) -> str:
        url = str(value or "").strip()
        parts = urlsplit(url)
        if parts.scheme != "https" or not parts.hostname or parts.username:
            raise PluginServiceError("请输入有效的 HTTPS 地址。")
        return url

    async def _fetch[T: BaseModel](
        self, url: str, model: type[T], proxy: str | None
    ) -> tuple[T, str]:
        """Download and validate a JSON document.

        Args:
            url: HTTPS URL of the document.
            model: Model describing the document.
            proxy: Optional mirror prefix, used for GitHub URLs only.

        Returns:
            The parsed document and the SHA-256 digest of its bytes.

        Raises:
            PluginServiceError: If the download fails or the document is invalid.
        """
        request_url = url
        if proxy and urlsplit(url).hostname in GITHUB_HOSTS:
            request_url = f"{proxy.removesuffix('/')}/{url}"
        content = bytearray()
        try:
            async with (
                aiohttp.ClientSession(
                    trust_env=True,
                    timeout=aiohttp.ClientTimeout(total=BUNDLE_REQUEST_TIMEOUT_SECONDS),
                    connector=aiohttp.TCPConnector(
                        ssl=ssl.create_default_context(cafile=certifi.where())
                    ),
                ) as session,
                session.get(request_url) as response,
            ):
                response.raise_for_status()
                if request_url == url and response.url.scheme != "https":
                    raise PluginServiceError("套装文件被重定向到了非 HTTPS 地址。")
                async for chunk in response.content.iter_chunked(64 * 1024):
                    content.extend(chunk)
                    if len(content) > BUNDLE_DOCUMENT_MAX_BYTES:
                        raise PluginServiceError("套装文件超过 1MB。")
        except (aiohttp.ClientError, TimeoutError) as exc:
            raise PluginServiceError(
                f"Failed to fetch bundle document {url}: {exc}",
                public_message="获取套装文件失败，请检查地址和网络连接。",
            ) from exc
        try:
            document = model.model_validate_json(bytes(content))
        except ValidationError as exc:
            details = "; ".join(
                f"{'.'.join(map(str, item['loc']))}: {item['msg']}"
                for item in exc.errors()[:5]
            )
            raise PluginServiceError(f"套装文件格式错误：{details}") from exc
        return document, hashlib.sha256(content).hexdigest()

    @staticmethod
    def _install_payload(spec: BundlePlugin, proxy: str | None) -> dict[str, Any]:
        if spec.repo:
            return {"url": spec.repo, "proxy": proxy}
        return {
            "install_method": "market",
            "market_plugin_id": spec.market_plugin_id,
            "registry_url": spec.registry_url,
            "proxy": proxy,
        }

    async def _plan(
        self, manifest: BundleManifest, proxy: str | None
    ) -> list[dict[str, Any]]:
        install_sources = await self.plugins.get_plugin_install_sources()
        limit = asyncio.Semaphore(BUNDLE_INSPECTION_CONCURRENCY)

        async def plan(spec: BundlePlugin) -> dict[str, Any]:
            item = {
                "name": spec.name,
                "required": spec.required,
                "action": "blocked",
                "reason": None,
                "current_version": None,
                "target_version": None,
                "changes": [],
                "ignored": [],
            }
            try:
                async with limit:
                    await self._plan_plugin(spec, item, install_sources, proxy)
            except PluginServiceError as exc:
                item["action"] = "blocked"
                item["reason"] = exc.public_message
            return item

        return list(await asyncio.gather(*map(plan, manifest.plugins)))

    async def _plan_plugin(
        self,
        spec: BundlePlugin,
        item: dict[str, Any],
        install_sources: dict[str, dict[str, Any]],
        proxy: str | None,
    ) -> None:
        """Fill in the action and configuration changes for one plugin.

        Args:
            spec: Plugin declared by the manifest.
            item: Plan item to complete.
            install_sources: Recorded sources of the installed plugins.
            proxy: Optional GitHub mirror prefix.

        Raises:
            PluginServiceError: If the plugin cannot be installed or configured.
        """
        plugin, failed_dir_name = self.plugins.resolve_installed_plugin(spec.name)
        if failed_dir_name is not None:
            raise PluginServiceError("该插件已安装但加载失败，请先修复或卸载。")
        if plugin:
            item["current_version"] = item["target_version"] = plugin.version
        if plugin and _satisfies(plugin.version, spec.version):
            item["action"] = "keep"
            _, changes, item["ignored"] = self._merge(spec)
            item["changes"] = [
                change for change in changes if change["old"] != change["new"]
            ]
            return

        repo = spec.repo
        if not repo:
            info = await self.plugins.resolve_market_install_info(
                self._install_payload(spec, proxy)
            )
            repo = info["repo"] if info else ""
        if plugin:
            if plugin.reserved:
                raise PluginServiceError("系统插件的版本不满足套装要求。")
            source = self.plugins.resolve_effective_plugin_install_source(
                plugin, install_sources
            )
            if not self._same_repository(
                repo, (source or {}).get("repo") or plugin.repo
            ):
                # Same-name plugins from other repositories must not be replaced.
                raise PluginServiceError("已安装的同名插件来自其他仓库，不会覆盖。")
        metadata, _ = await self.plugins.validate_plugin_repo(
            {"url": repo, "proxy": proxy}
        )
        item["target_version"] = metadata["version"]
        if metadata["name"] != spec.name:
            raise PluginServiceError(
                f"仓库中的插件名称是 {metadata['name']}，与清单不一致。"
            )
        if not metadata["astrbot_version_supported"]:
            raise PluginServiceError(str(metadata["astrbot_support_message"]))
        if not _satisfies(metadata["version"], spec.version):
            raise PluginServiceError(
                f"仓库版本 {metadata['version']} 不满足要求 {spec.version}。"
            )
        item["action"] = "update" if plugin else "install"
        # The schema is only known after installation, so nothing is ignored yet.
        config = plugin.config if plugin and plugin.config else None
        for path, value, _ in _iter_patch(
            spec.config, getattr(config, "schema", None) if config else None
        ):
            change = {"path": list(path), "new": value}
            if config is not None:
                change["old"] = copy.deepcopy(_get_path(config, path))
            if "old" not in change or change["old"] != value:
                item["changes"].append(change)

    @staticmethod
    def _same_repository(left: str | None, right: str | None) -> bool:
        try:
            left, right = (
                normalize_repository_url(url or "").lower().removesuffix(".git")
                for url in (left, right)
            )
        except ValueError:
            return False
        return left == right

    def _loaded(self, name: str) -> StarMetadata | None:
        return self.config_files.get_plugin_metadata_by_name(name)

    def _verify_installed(self, spec: BundlePlugin) -> None:
        plugin = self._loaded(spec.name)
        if plugin is None:
            raise PluginServiceError("插件安装后未能加载。")
        if not _satisfies(plugin.version, spec.version):
            raise PluginServiceError(
                f"安装的版本 {plugin.version} 不满足要求 {spec.version}。"
            )

    def _merge(
        self, spec: BundlePlugin
    ) -> tuple[dict[str, Any], list[dict[str, Any]], list[list[str]]]:
        """Merge a bundle's values into an installed plugin's configuration.

        Args:
            spec: Plugin declared by the manifest.

        Returns:
            The merged configuration, the old and new value of every key the
            bundle sets, and the keys the plugin does not accept.

        Raises:
            PluginServiceError: If a value does not match the plugin's schema.
        """
        plugin = self._loaded(spec.name)
        config = plugin.config if plugin and plugin.config else {}
        schema = getattr(config, "schema", None) or {}
        merged = copy.deepcopy(dict(config))
        paths = []
        ignored = []
        for path, value, accepted in _iter_patch(spec.config, schema):
            if accepted:
                _set_path(merged, path, value)
                paths.append(path)
            else:
                ignored.append(list(path))
        if not paths:
            return merged, [], ignored
        errors, merged = validate_config(merged, schema, is_core=False)
        if errors:
            raise PluginServiceError(f"套装配置校验未通过：{'；'.join(errors)}")
        return (
            merged,
            [
                {
                    "path": list(path),
                    "old": copy.deepcopy(_get_path(config, path)),
                    "new": copy.deepcopy(_get_path(merged, path)),
                }
                for path in paths
            ],
            ignored,
        )

    async def _restore(
        self,
        entry: dict[str, Any],
        others: list[dict[str, Any]],
        *,
        force: bool = False,
    ) -> tuple[list[list[str]], list[list[str]]]:
        """Restore the values a bundle replaced in one plugin's configuration.

        Args:
            entry: Plugin entry of a bundle record.
            others: Changes other bundles made to the same plugin. A change built
                on this bundle's value takes over its old value.
            force: Whether to restore values that changed since.

        Returns:
            The restored key paths and the key paths left alone.
        """
        plugin = self._loaded(entry["name"])
        config = plugin.config if plugin and plugin.config else None
        if config is None:
            return [], []
        merged = copy.deepcopy(dict(config))
        restored = []
        kept = []
        for change in entry["changes"]:
            path, old, new = change["path"], change["old"], change["new"]
            current = _get_path(config, path)
            claims = [other for other in others if other["path"] == path]
            claimed = any(claim["new"] == current for claim in claims)
            for claim in claims:
                if claim["old"] == new:
                    claim["old"] = old
            if current == old:
                continue
            if force or (current == new and not claimed):
                _set_path(merged, path, old)
                restored.append(path)
            else:
                kept.append(path)
        if restored:
            await self.config_files.save_plugin_configs(merged, entry["name"])
        return restored, kept

    async def _remove_plugin(self, name: str) -> bool:
        """Uninstall a plugin, keeping its configuration file and data.

        Args:
            name: Plugin name.

        Returns:
            Whether an installed plugin was removed.
        """
        plugin, failed_dir_name = self.plugins.resolve_installed_plugin(name)
        if failed_dir_name is not None:
            await self.plugins.uninstall_failed_plugin({"dir_name": failed_dir_name})
        elif plugin:
            await self.plugins.uninstall_plugin({"name": plugin.name})
        return plugin is not None

    async def _roll_back(self, entries: list[dict[str, Any]], added: list[str]) -> None:
        for entry in reversed(entries):
            try:
                await self._restore(entry, [], force=True)
            except Exception:
                logger.warning(
                    "Failed to restore the configuration of %s",
                    entry["name"],
                    exc_info=True,
                )
        for name in reversed(added):
            try:
                await self._remove_plugin(name)
            except Exception:
                logger.warning(
                    "Failed to remove plugin %s during rollback", name, exc_info=True
                )

    @staticmethod
    def _merge_entries(
        previous: dict[str, Any] | None, entries: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Carry rollback state over when a bundle is installed again.

        Args:
            previous: Existing record of the same bundle.
            entries: Plugin entries of the new installation.

        Returns:
            Entries that still restore the values from before the first
            installation, unless the user has edited them in between.
        """
        merged = {entry["name"]: entry for entry in entries}
        for old_entry in previous["plugins"] if previous else []:
            entry = merged.setdefault(old_entry["name"], old_entry)
            if entry is old_entry:
                continue
            entry["installed"] = entry["installed"] or old_entry["installed"]
            changes = {tuple(change["path"]): change for change in entry["changes"]}
            for old_change in old_entry["changes"]:
                change = changes.get(tuple(old_change["path"]))
                if change is None:
                    entry["changes"].append(old_change)
                elif change["old"] == old_change["new"]:
                    change["old"] = old_change["old"]
        return list(merged.values())


__all__ = ["PluginBundleService"]
