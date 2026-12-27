import json
from types import SimpleNamespace

import pytest

from astrbot.core.config.astrbot_config import AstrBotConfig
from astrbot.core.star.star import StarMetadata, star_registry
from astrbot.dashboard.services import plugin_bundle_service, plugin_service
from astrbot.dashboard.services.config_service import ConfigFileService
from astrbot.dashboard.services.plugin_bundle_service import PluginBundleService
from astrbot.dashboard.services.plugin_service import PluginService, PluginServiceError

SCHEMA = {
    "limit": {"type": "int", "default": 1},
    "token": {"type": "string", "default": "user-token"},
    "window": {
        "type": "object",
        "items": {
            "start": {"type": "int", "default": 8},
            "end": {"type": "int", "default": 20},
        },
    },
}
URL = "https://example.com/bundle.json"


class FakePluginManager:
    """Installs plugins from an in-memory repository table."""

    def __init__(self, config_dir) -> None:
        self.config_dir = config_dir
        self.repositories: dict[str, str] = {}
        self.broken_installs: set[str] = set()
        self.broken_reloads: set[str] = set()
        self.failed_plugin_dict: dict = {}
        self.context = SimpleNamespace(
            get_all_stars=lambda: star_registry,
            get_registered_star=lambda name: next(
                (star for star in star_registry if star.name == name), None
            ),
        )

    def load(self, name: str, version: str = "1.0") -> StarMetadata:
        star_registry[:] = [star for star in star_registry if star.name != name]
        plugin = StarMetadata(
            name=name,
            author="owner",
            version=version,
            repo=f"https://github.com/owner/{name}",
            root_dir_name=name,
            config=AstrBotConfig(
                config_path=str(self.config_dir / f"{name}_config.json"),
                schema=SCHEMA,
            ),
        )
        star_registry.append(plugin)
        return plugin

    def _validate_astrbot_version_specifier(self, _spec):
        return True, None

    async def inspect_plugin_repository(self, repo_url, _proxy=""):
        name = repo_url.rsplit("/", 1)[-1]
        if name not in self.repositories:
            raise ValueError("no such repository")
        return {"name": name, "version": self.repositories[name]}

    async def install_plugin(self, repo_url, _proxy="", *, download_url=""):
        name = repo_url.rsplit("/", 1)[-1]
        if name in self.broken_installs:
            self.failed_plugin_dict[name] = {"name": name, "error": "import error"}
            raise RuntimeError("import error")
        self.load(name, self.repositories[name])
        return {"name": name, "repo": repo_url}

    async def uninstall_plugin(self, name, **_options):
        star_registry[:] = [star for star in star_registry if star.name != name]

    async def uninstall_failed_plugin(self, name, **_options):
        del self.failed_plugin_dict[name]

    async def reload(self, name):
        return (False, "bad setting") if name in self.broken_reloads else (True, None)


@pytest.fixture
def env(monkeypatch, tmp_path):
    """A bundle service whose only fakes are the network and plugin loading."""
    store: dict = {}

    async def global_get(key, default=None):
        return store.get(key, default)

    async def global_put(key, value):
        # Round-trip like the database, so records must be serializable.
        store[key] = json.loads(json.dumps(value))

    async def no_sync(*_args):
        return None

    for module in (plugin_service, plugin_bundle_service):
        monkeypatch.setattr(
            module, "sp", SimpleNamespace(global_get=global_get, global_put=global_put)
        )
    monkeypatch.setattr(plugin_service, "sync_skills_to_active_sandboxes", no_sync)
    original = list(star_registry)
    star_registry.clear()

    manager = FakePluginManager(tmp_path)
    service = PluginBundleService(
        PluginService(None, manager, demo_mode=False),
        ConfigFileService(SimpleNamespace(plugin_manager=manager)),
    )
    manifests: dict[str, str] = {}

    async def fetch(url, model, _proxy):
        return model.model_validate_json(manifests[url]), str(hash(manifests[url]))

    monkeypatch.setattr(service, "_fetch", fetch)

    def publish(plugins, bundle_id="owner/astrbot_bundle_kit", url=URL):
        manifests[url] = json.dumps(
            {
                "schema_version": 1,
                "id": bundle_id,
                "plugins": [
                    {"repo": f"https://github.com/owner/{item['name']}", **item}
                    for item in plugins
                ],
            }
        )

    async def install(url=URL):
        preview = await service.preview({"url": url})
        return await service.install({"url": url, "digest": preview["digest"]})

    yield SimpleNamespace(
        service=service, manager=manager, publish=publish, install=install, store=store
    )
    star_registry[:] = original


def _config(name: str) -> dict:
    return dict(next(star for star in star_registry if star.name == name).config)


@pytest.mark.asyncio
async def test_bundle_merges_settings_and_uninstall_restores_only_its_own(env):
    env.manager.load("plugin_a")
    env.manager.repositories["plugin_b"] = "2.1"
    env.publish(
        [
            {
                "name": "plugin_a",
                "config": {"limit": 5, "window": {"start": 9}, "gone": 1},
            },
            {"name": "plugin_b", "version": ">=2", "config": {"limit": 7}},
        ]
    )

    preview = await env.service.preview({"url": URL})
    assert [item["action"] for item in preview["plugins"]] == ["keep", "install"]
    assert preview["plugins"][0]["changes"] == [
        {"path": ["limit"], "old": 1, "new": 5},
        {"path": ["window", "start"], "old": 8, "new": 9},
    ]
    assert preview["plugins"][0]["ignored"] == [["gone"]]
    assert _config("plugin_a")["limit"] == 1

    await env.install()
    assert _config("plugin_a") == {
        "limit": 5,
        "token": "user-token",
        "window": {"start": 9, "end": 20},
    }
    assert _config("plugin_b")["limit"] == 7

    # A later edit by the user survives the uninstall.
    plugin_a = env.manager.context.get_registered_star("plugin_a")
    plugin_a.config.save_config({"limit": 42})
    result = await env.service.uninstall(
        {"bundle_id": "owner/astrbot_bundle_kit", "remove_plugins": True}
    )
    assert _config("plugin_a")["limit"] == 42
    assert _config("plugin_a")["window"] == {"start": 8, "end": 20}
    assert {item["name"]: item["removed"] for item in result["results"]} == {
        "plugin_a": False,
        "plugin_b": True,
    }
    assert await env.service.list_installed() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["install", "reload", "invalid_value"])
async def test_required_plugin_failure_rolls_back_everything(env, failure):
    env.manager.load("plugin_a")
    env.manager.repositories.update(plugin_b="1.0", plugin_c="1.0")
    if failure == "install":
        env.manager.broken_installs.add("plugin_c")
    elif failure == "reload":
        env.manager.broken_reloads.add("plugin_c")
    limit = "many" if failure == "invalid_value" else 3
    env.publish(
        [
            {"name": "plugin_a", "config": {"limit": 5}},
            {"name": "plugin_b"},
            {"name": "plugin_c", "config": {"limit": limit}},
        ]
    )

    with pytest.raises(PluginServiceError, match="plugin_c"):
        await env.install()

    assert _config("plugin_a")["limit"] == 1
    assert [star.name for star in star_registry] == ["plugin_a"]
    assert env.manager.failed_plugin_dict == {}
    assert await env.service.list_installed() == []


@pytest.mark.asyncio
async def test_optional_plugin_failure_does_not_stop_the_bundle(env):
    env.manager.repositories.update(plugin_a="1.0", plugin_b="1.0")
    env.manager.broken_installs.add("plugin_a")
    env.publish(
        [
            {"name": "plugin_a", "required": False},
            {"name": "plugin_missing", "required": False},
            {"name": "plugin_b", "config": {"limit": 4}},
        ]
    )

    result = await env.install()

    assert [bool(item["error"]) for item in result["results"]] == [True, True, False]
    assert [entry["name"] for entry in result["bundle"]["plugins"]] == ["plugin_b"]
    assert env.manager.failed_plugin_dict == {}
    assert _config("plugin_b")["limit"] == 4


@pytest.mark.asyncio
async def test_changed_manifest_must_be_previewed_again(env):
    env.manager.load("plugin_a")
    env.publish([{"name": "plugin_a", "config": {"limit": 5}}])
    digest = (await env.service.preview({"url": URL}))["digest"]
    env.publish([{"name": "plugin_a", "config": {"limit": 99}}])

    with pytest.raises(PluginServiceError, match="changed after the preview"):
        await env.service.install({"url": URL, "digest": digest})

    assert _config("plugin_a")["limit"] == 1


@pytest.mark.asyncio
async def test_same_name_plugin_from_another_repository_is_not_replaced(env):
    plugin = env.manager.load("plugin_a", "1.0")
    plugin.repo = "https://github.com/someone-else/plugin_a"
    env.manager.repositories["plugin_a"] = "2.0"
    env.publish([{"name": "plugin_a", "version": ">=2"}])

    preview = await env.service.preview({"url": URL})
    assert preview["installable"] is False
    assert preview["plugins"][0]["action"] == "blocked"
    with pytest.raises(PluginServiceError):
        await env.install()
    assert plugin in star_registry


@pytest.mark.asyncio
@pytest.mark.parametrize("second_limit", [5, 6])
@pytest.mark.parametrize("uninstall_first", ["one", "two"])
async def test_overlapping_bundles_restore_the_original_value(
    env, second_limit, uninstall_first
):
    env.manager.repositories["plugin_a"] = "1.0"
    limits = {"one": 5, "two": second_limit}
    for name, limit in limits.items():
        url = f"https://example.com/{name}.json"
        env.publish(
            [{"name": "plugin_a", "config": {"limit": limit}}],
            bundle_id=f"owner/astrbot_bundle_{name}",
            url=url,
        )
        await env.install(url)

    remaining = "two" if uninstall_first == "one" else "one"
    await env.service.uninstall(
        {
            "bundle_id": f"owner/astrbot_bundle_{uninstall_first}",
            "remove_plugins": True,
        }
    )
    assert _config("plugin_a")["limit"] == limits[remaining]

    await env.service.uninstall({"bundle_id": f"owner/astrbot_bundle_{remaining}"})
    assert _config("plugin_a")["limit"] == 1


@pytest.mark.asyncio
async def test_reinstalling_a_bundle_keeps_the_original_values(env):
    env.manager.load("plugin_a")
    for limit in (5, 6):
        env.publish([{"name": "plugin_a", "config": {"limit": limit}}])
        await env.install()
    assert _config("plugin_a")["limit"] == 6

    await env.service.uninstall({"bundle_id": "owner/astrbot_bundle_kit"})
    assert _config("plugin_a")["limit"] == 1
