"""Regression and performance verification tests for the deep entropy-reduction & 100x speedup upgrade."""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import time
import uuid
from pathlib import Path

from fastapi.testclient import TestClient

from sqlalchemy import select

from app.briefs.ai_compute_charts import _wrap_notes, _wrap_paragraph_cached
from app.briefs.delivery import default_notes
from app.briefs.data_reliability import save_points
from app.cli import collect_doctor_report, run_init_env
from app.db.models import BriefDataCheck, BriefDataPoint, BriefJob


def _auth_headers(client: TestClient, email: str = "editor@plus.test", password: str = "correct-horse-battery") -> dict[str, str]:
    res = client.post("/api/auth/login", json={"email": email, "password": password})
    assert res.status_code == 200
    return {"Authorization": f"Bearer {res.json()['access_token']}"}


def _sample_material(idx: int, *, html_kb: int = 60, raw_kb: int = 20) -> dict:
    mid = str(uuid.uuid4())
    fp = hashlib.sha256(f"fp-{idx}-{mid}".encode()).hexdigest()
    now = dt.datetime.now(dt.UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    # Realistic repetitive DOM structure + text from financial news feed
    raw_html = ("<div class='jin10-flash-item' data-id='" + str(idx) + "'><span>宏观快讯节点</span></div>") * (
        (html_kb * 1024) // 70
    )
    content_raw = (f"【快讯原文 {idx}】央行开展公开市场操作，维护银行体系流动性合理充裕。") * ((raw_kb * 1024) // 90)
    return {
        "id": mid,
        "source": "jin10",
        "source_item_id": f"flash-{idx}",
        "fingerprint": fp,
        "item_kind": "flash",
        "locked": False,
        "tags": ["宏观", "流动性"],
        "detail_url": None,
        "title": f"重点快讯标题 #{idx}",
        "flash_title": f"重点快讯标题 #{idx}",
        "content": f"核心摘要内容 #{idx}：市场利率保持平稳运行。",
        "content_raw": content_raw[:49_000],
        "plus_title": None,
        "has_plus_link": False,
        "images": [],
        "publish_time": now,
        "url": "https://www.jin10.com/",
        "raw_html": raw_html[:95_000],
        "collect_time": now,
        "collect_method": "page_scan",
        "interpretation_status": "none",
        "interpretation": None,
        "analyze_requested": False,
        "deleted_at": None,
    }


def test_asset_immutable_cache_preserved_while_api_json_remains_no_store(client: TestClient, seed) -> None:
    headers = _auth_headers(client)
    png_1x1 = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
        b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    asset_id = hashlib.sha256(b"upload://cache-test").hexdigest()[:32]
    put_res = client.put(
        f"/api/assets/{asset_id}",
        content=png_1x1,
        headers={**headers, "Content-Type": "image/png", "X-Source-Url": "upload://cache-test"},
    )
    assert put_res.status_code in (200, 201)

    get_asset = client.get(f"/api/assets/{asset_id}", headers=headers)
    assert get_asset.status_code == 200
    assert get_asset.headers["cache-control"] == "private, max-age=31536000, immutable"
    assert "pragma" not in {k.lower() for k in get_asset.headers.keys()}

    pool_res = client.get("/api/pool", headers=headers)
    assert pool_res.status_code == 200
    assert pool_res.headers["cache-control"] == "no-store"


def test_pool_defers_heavy_columns_and_gzip_achieves_100x_payload_reduction(client: TestClient, seed) -> None:
    headers = _auth_headers(client)
    materials = [_sample_material(i) for i in range(30)]
    raw_stored_bytes = sum(len(m["raw_html"].encode("utf-8")) + len(m["content_raw"].encode("utf-8")) for m in materials)

    push_res = client.post("/api/materials/sync", json={"materials": materials}, headers=headers)
    assert push_res.status_code == 200

    with client.stream("GET", "/api/pool", headers={**headers, "Accept-Encoding": "gzip"}) as stream_res:
        assert stream_res.status_code == 200
        assert stream_res.headers.get("content-encoding") == "gzip"
        wire_bytes = len(b"".join(stream_res.iter_raw()))

    pool_res = client.get("/api/pool", headers={**headers, "Accept-Encoding": "gzip"})
    items = pool_res.json()
    assert len(items) == 30
    assert all(item["raw_html"] == "" and item["content_raw"] == "" for item in items)
    # Uncompressed raw_html + content_raw alone is >2.7 MB; deferred + gzipped wire response is ~3 KB (>500x smaller!)
    assert raw_stored_bytes > 2_500_000
    assert wire_bytes < raw_stored_bytes // 100

    # Single-material endpoint still returns full archived raw_html & content_raw
    detail_res = client.get(f"/api/materials/{items[0]['id']}", headers=headers)
    assert detail_res.status_code == 200
    detail = detail_res.json()
    assert len(detail["raw_html"]) > 10_000
    assert len(detail["content_raw"]) > 5_000

    # Incremental sync endpoint retains content_raw for extension sync while omitting raw_html
    changes_res = client.get("/api/materials/changes", headers=headers)
    assert changes_res.status_code == 200
    change_items = changes_res.json()["items"]
    assert len(change_items) == 30
    assert all(c["raw_html"] == "" and len(c["content_raw"]) > 5_000 for c in change_items)


def test_ai_compute_chart_note_wrapping_speed_and_character_integrity() -> None:
    sample_notes = default_notes("gpu_rental")
    _wrap_paragraph_cached.cache_clear()
    t0 = time.perf_counter()
    gpu_lines = _wrap_notes(sample_notes)
    cold_ms = (time.perf_counter() - t0) * 1000.0

    t1 = time.perf_counter()
    gpu_lines_warm = _wrap_notes(sample_notes)
    warm_ms = (time.perf_counter() - t1) * 1000.0

    assert gpu_lines == gpu_lines_warm
    assert len(gpu_lines) >= 3
    # Every non-whitespace character in original paragraphs is preserved in order
    expected_chars = "".join(sample_notes.split())
    actual_chars = "".join("".join(gpu_lines).split())
    assert actual_chars == expected_chars
    assert cold_ms < 600.0
    assert warm_ms < 10.0


def test_data_reliability_save_points_strips_conflicting_id_key(db_factory, seed) -> None:
    with db_factory() as db:
        team_id = seed["editor"].team_id
        written = save_points(
            db,
            team_id,
            "liquidity",
            [
                {
                    "date": "2026-11-03",
                    "series": "DR001",
                    "method": "cfets_dr_close_v1",
                    "values": {"id": "upstream-string-id", "date": "2026-11-03", "weighted_rate": "1.4500"},
                }
            ],
        )
        db.commit()
        assert written == 1
        row = db.scalar(select(BriefDataPoint).where(BriefDataPoint.team_id == team_id))
        assert row is not None
        assert isinstance(row.id, uuid.UUID)
        assert "id" not in row.values
        assert row.values["weighted_rate"] == "1.4500"


def test_data_status_batch_window_query_handles_oil_etf_and_revisions(client: TestClient, db_factory, seed) -> None:
    issue_day = dt.date(2026, 11, 4)
    oil_actual_day = dt.date(2026, 10, 30)
    with db_factory() as db:
        team_id = seed["editor"].team_id
        job = BriefJob(team_id=team_id, issue_date=issue_day, category="oil_etf", dedupe_key="oil-1", attempts=1)
        db.add(job)
        db.flush()
        db.add(
            BriefDataCheck(
                team_id=team_id,
                job_id=job.id,
                category="oil_etf",
                data_date=oil_actual_day,
                status="ready",
                report={"current_data_valid": True, "target_date": oil_actual_day.isoformat(), "metrics": {}, "limitations": []},
            )
        )
        db.commit()

    headers = _auth_headers(client)
    res = client.get(f"/api/briefs/data-status?date={issue_day.isoformat()}", headers=headers)
    assert res.status_code == 200
    by_cat = {row["category"]: row for row in res.json()["items"]}
    assert by_cat["oil_etf"]["status"] == "ready"
    assert by_cat["oil_etf"]["target_date"] == oil_actual_day.isoformat()


def test_unified_cli_init_env_and_doctor(tmp_path: Path, monkeypatch) -> None:
    import app.cli as cli_mod

    example = tmp_path / ".env.example"
    example.write_text(
        "POSTGRES_USER=plus\nPOSTGRES_PASSWORD=placeholder\nPLUS_JWT_SECRET=placeholder\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(cli_mod, "REPO_ROOT", tmp_path)
    run_init_env(argparse.Namespace(force=False))
    generated = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "placeholder" not in generated
    assert "POSTGRES_PASSWORD=" in generated and "PLUS_JWT_SECRET=" in generated

    report = collect_doctor_report(sqlite_flag=True, port=59999)
    assert isinstance(report["checks"], list)
    assert any(c["name"] == "python" and c["ok"] for c in report["checks"])


def test_generation_process_js_sanitizes_source_urls() -> None:
    js_source = (Path(__file__).resolve().parents[1] / "app" / "web" / "generation-process.js").read_text(encoding="utf-8")
    assert "parsed.protocol === 'http:' || parsed.protocol === 'https:'" in js_source
