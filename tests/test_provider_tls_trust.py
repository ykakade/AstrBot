"""End-to-end TLS checks for the provider connection test in the WebUI."""

import asyncio
import datetime
import json
import ssl
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from astrbot.core.provider.sources.openai_source import ProviderOpenAIOfficial
from astrbot.core.utils import network_utils
from astrbot.dashboard.services.config_service import ProviderConfigService

COMPLETION = {
    "id": "chatcmpl-1",
    "object": "chat.completion",
    "created": 0,
    "model": "relay-model",
    "choices": [
        {
            "index": 0,
            "finish_reason": "stop",
            "message": {"role": "assistant", "content": "PONG"},
        }
    ],
}


def _write_localhost_certificate(directory: Path) -> tuple[Path, Path]:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.datetime.now(datetime.UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False
        )
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    cert_path, key_path = directory / "cert.pem", directory / "key.pem"
    cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return cert_path, key_path


async def _serve_completion(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> None:
    try:
        head = (await reader.readuntil(b"\r\n\r\n")).decode().lower()
        length = int(head.split("content-length:")[1].split("\r\n")[0])
        await reader.readexactly(length)
        body = json.dumps(COMPLETION).encode()
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
            b"Connection: close\r\nContent-Length: %d\r\n\r\n%s" % (len(body), body)
        )
        await writer.drain()
    finally:
        writer.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("trust_store", [None, "auto", "certifi"])
async def test_provider_check_uses_selected_trust_store(
    trust_store: str | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the default store trusts a system CA; certifi must still verify."""
    for name in ("SSL_CERT_FILE", "SSL_CERT_DIR", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    cert_path, key_path = _write_localhost_certificate(tmp_path)
    # Stand in for a CA that is installed in the system store but not in certifi.
    monkeypatch.setattr(
        network_utils,
        "_SYSTEM_SSL_CTX",
        ssl.create_default_context(cafile=str(cert_path)),
    )
    server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_context.load_cert_chain(cert_path, key_path)
    server = await asyncio.start_server(
        _serve_completion, "127.0.0.1", 0, ssl=server_context
    )
    port = server.sockets[0].getsockname()[1]
    config = {
        "id": "relay",
        "type": "openai_chat_completion",
        "model": "relay-model",
        "key": ["test-key"],
        "api_base": f"https://localhost:{port}/v1",
    }
    if trust_store is not None:
        config["ssl_trust_store"] = trust_store
    provider = ProviderOpenAIOfficial(config, {})
    service = ProviderConfigService.__new__(ProviderConfigService)
    service.provider_manager = SimpleNamespace(inst_map={"relay": provider})

    try:
        result = await service.test_provider("relay")
    finally:
        await provider.terminate()
        server.close()

    if trust_store == "certifi":
        assert result["status"] == "unavailable"
        # The generic SDK message alone does not say that TLS failed.
        assert "cause: ConnectError" in result["error"]
        assert "CERTIFICATE_VERIFY_FAILED" in result["error"]
    else:
        assert result["status"] == "available", result["error"]
