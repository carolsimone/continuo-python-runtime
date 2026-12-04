"""Unit tests for the s3 module — no boto3 network calls."""

from continuo_python_runtime.validation import s3


def test_make_s3_client_passes_only_endpoint_when_set(monkeypatch):
    """Only S3_ENDPOINT_URL is forwarded; credentials are left to boto3's chain."""
    captured = {}

    def _fake_client(service, **kwargs):
        captured["service"] = service
        captured["kwargs"] = kwargs
        return object()

    monkeypatch.setattr(s3.boto3, "client", _fake_client)
    monkeypatch.setenv("S3_ENDPOINT_URL", "http://minio:9000")
    s3.make_s3_client()
    assert captured["service"] == "s3"
    assert captured["kwargs"] == {"endpoint_url": "http://minio:9000"}


def test_make_s3_client_no_endpoint_passes_no_kwargs(monkeypatch):
    """With no S3_ENDPOINT_URL, boto3.client is called with no extra kwargs."""
    captured = {}
    monkeypatch.setattr(s3.boto3, "client", lambda service, **kw: captured.update(kw) or object())
    monkeypatch.delenv("S3_ENDPOINT_URL", raising=False)
    s3.make_s3_client()
    assert captured == {}
