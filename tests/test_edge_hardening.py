"""Edge Collector v0.3.1 security hardening: k>=5 floor, nested-dir rejection, installation-level
release history across distinct out_dirs, fail-closed missing window, changed re-export refusal,
spill cleanup, optional stay_bucket suppression, BA routing, and external DPO memo."""

from __future__ import annotations

import csv

import duckdb
import pytest

from vektor_alloc import catalog, dpo_memo, synth
from vektor_alloc.edge.collector import PrivacyCheckError, run_collector


def _read_parquet(path):
    return duckdb.sql(f"SELECT * FROM read_parquet('{path.as_posix()}')").df()


def _write_simple_fall(path, dis_dates: list[str], site_id: str = "990000101"):
    with path.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(synth.FALL_HEADER)
        for i, dis in enumerate(dis_dates):
            row = [""] * len(synth.FALL_HEADER)
            row[synth.FALL_HEADER.index("IK")] = "990000001"
            row[synth.FALL_HEADER.index("Entlassender-Standort")] = site_id
            row[synth.FALL_HEADER.index("Entgeltbereich")] = "DRG"
            row[synth.FALL_HEADER.index("KH-internes-Kennzeichen")] = f"C-{i:04d}"
            row[synth.FALL_HEADER.index("Aufnahmedatum")] = (dis[:8] + "0800") if dis else ""
            row[synth.FALL_HEADER.index("Entlassungsdatum")] = (dis[:8] + "1800") if dis else ""
            row[synth.FALL_HEADER.index("Leistungsgruppe")] = "LG001"
            w.writerow(row)


def test_k_below_5_is_refused(tmp_path, hospital_files):
    for bad_k in (1, 2, 4):
        with pytest.raises(ValueError, match="at least 5"):
            run_collector(hospital_files["fall"], tmp_path / f"out_{bad_k}", k=bad_k)


def test_nested_or_equal_dirs_and_history_inside_out_are_refused(tmp_path, hospital_files):
    out = tmp_path / "export"
    with pytest.raises(ValueError, match="differ"):
        run_collector(hospital_files["fall"], out, local_dir=out)
    with pytest.raises(ValueError, match="inside out_dir"):
        run_collector(hospital_files["fall"], out, local_dir=out / "nested_local")
    with pytest.raises(ValueError, match="inside local_dir"):
        run_collector(hospital_files["fall"], tmp_path / "local" / "nested_out", local_dir=tmp_path / "local")
    with pytest.raises(ValueError, match="history_path must not be inside out_dir"):
        run_collector(hospital_files["fall"], out, history_path=out / "release_history.json")


def test_two_runs_into_different_out_dirs_share_installation_history_and_block_overlap(tmp_path, monkeypatch):
    """Exporting into export_2026_06 after export_2026_05 must share the installation history and fail closed."""
    inst_history = tmp_path / "state" / "release_history.json"
    monkeypatch.setenv("VEKTOR_EDGE_HISTORY", str(inst_history))

    fall_jan_may = tmp_path / "fall_2026_05.csv"
    fall_jan_jun = tmp_path / "fall_2026_06.csv"
    fall_q3 = tmp_path / "fall_2026_q3.csv"

    _write_simple_fall(fall_jan_may, ["20260115"] * 5 + ["20260520"] * 5)
    _write_simple_fall(fall_jan_jun, ["20260115"] * 5 + ["20260520"] * 5 + ["20260610"] * 5)
    _write_simple_fall(fall_q3, ["20260715"] * 5 + ["20260920"] * 5)

    # Run 1 into export_2026_05 (no local_dir or history_path passed!)
    run1 = run_collector(fall_jan_may, tmp_path / "export_2026_05")
    assert inst_history.exists()
    assert not (run1.local_dir / ".duckdb_tmp").exists()
    assert run1.manifest["privacy_checks"]["release_period_check"] == "passed"

    # Run 2 into a brand-new folder export_2026_06 -> must still be blocked by installation history!
    with pytest.raises(PrivacyCheckError, match="Overlapping export window"):
        run_collector(fall_jan_jun, tmp_path / "export_2026_06")

    # Disjoint Q3 export into export_2026_q3 succeeds cleanly
    run_q3 = run_collector(fall_q3, tmp_path / "export_2026_q3")
    assert run_q3.manifest["privacy_checks"]["release_period_check"] == "passed"


def test_changed_reexport_of_released_window_blocked_and_missing_dates_fail_closed(tmp_path):
    hist = tmp_path / "release_history.json"
    fall_v1 = tmp_path / "fall_v1.csv"
    fall_v2 = tmp_path / "fall_v2.csv"
    fall_bad_dates = tmp_path / "fall_bad_dates.csv"

    _write_simple_fall(fall_v1, ["20260115"] * 6 + ["20260320"] * 6)
    # Late coding adds 1 case inside the exact same 2026-01..2026-03 window
    _write_simple_fall(fall_v2, ["20260115"] * 7 + ["20260320"] * 6)
    _write_simple_fall(fall_bad_dates, ["BADDATE"] * 6)

    # Unparseable discharge dates -> export window cannot be determined -> fail closed!
    with pytest.raises(PrivacyCheckError, match="Export period window cannot be determined"):
        run_collector(fall_bad_dates, tmp_path / "out_bad", history_path=hist)

    # First release passes
    r1 = run_collector(fall_v1, tmp_path / "out_v1", history_path=hist)
    assert r1.manifest["privacy_checks"]["release_period_check"] == "passed"

    # Exact identical re-export passes cleanly
    r1_again = run_collector(fall_v1, tmp_path / "out_v1_copy", history_path=hist)
    assert r1_again.manifest["privacy_checks"]["release_period_check"] == "reexport_identical"

    # Changed re-export of the same window (late coding) is refused by fingerprint guard!
    with pytest.raises(PrivacyCheckError, match="Changed re-export"):
        run_collector(fall_v2, tmp_path / "out_v2_blocked", history_path=hist)
    assert not (tmp_path / "out_v2_blocked" / "site_lg_year.parquet").exists()

    # DPO-approved correction release succeeds and logs status
    r2_ok = run_collector(fall_v2, tmp_path / "out_v2_approved", history_path=hist, allow_changed_reexport=True)
    assert r2_ok.manifest["privacy_checks"]["release_period_check"] == "dpo_approved_correction"


def test_stay_bucket_suppression_parent_lock_and_dpo_disable(edge_run, tmp_path, hospital_files):
    stay = _read_parquet(edge_run["out"] / "site_stay_bucket.parquet")
    lg = _read_parquet(edge_run["out"] / "site_lg_year.parquet")
    assert set(stay["stay_bucket"]) <= {"0_nights", "1_2_nights", "3plus_nights"}
    assert (stay.loc[~stay["is_suppressed"], "case_count"] >= 5).all()
    merged = stay.merge(
        lg[["site_id", "data_year", "service_group_code", "care_setting", "is_suppressed"]],
        on=["site_id", "data_year", "service_group_code", "care_setting"],
        suffixes=("_stay", "_lg"),
    )
    assert not (merged["is_suppressed_lg"] & ~merged["is_suppressed_stay"]).any()

    out_no_stay = tmp_path / "no_stay"
    run = run_collector(
        hospital_files["fall"], out_no_stay, include_stay_buckets=False, history_path=tmp_path / "h_no_stay.json"
    )
    assert not (out_no_stay / "site_stay_bucket.parquet").exists()
    assert run.manifest["privacy_checks"]["stay_bucket_parent_lock"] == "disabled_by_dpo_option"


def test_belegabteilung_routing_lg_structure_and_external_dpo_memo(tmp_path, fixture_catalog_csv):
    ha_rows = list(synth.FIXTURE_CATALOG.values())
    ba_rows = [{**r, "vorhalte_br": round(r["vorhalte_br"] * 0.5, 4), "rdrg_br": round(r["rdrg_br"] * 0.5, 4)}
               for r in ha_rows]
    ba_csv = tmp_path / "ba_catalog.csv"
    catalog.write_catalog_csv(ba_rows, ba_csv)

    fall_csv = tmp_path / "Fall.csv"
    grouping_csv = tmp_path / "grouping.csv"
    lg_struct_csv = tmp_path / "Krankenhausstruktur_Leistungsgruppen.csv"

    with fall_csv.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(synth.FALL_HEADER)
        for i in range(10):
            row = [""] * len(synth.FALL_HEADER)
            row[synth.FALL_HEADER.index("IK")] = "990000001"
            row[synth.FALL_HEADER.index("Entlassender-Standort")] = "990000101"
            row[synth.FALL_HEADER.index("Entgeltbereich")] = "DRG"
            row[synth.FALL_HEADER.index("KH-internes-Kennzeichen")] = f"CASE-BA-{i:03d}"
            row[synth.FALL_HEADER.index("Aufnahmedatum")] = "202503010900"
            row[synth.FALL_HEADER.index("Entlassungsdatum")] = "202503071000"
            row[synth.FALL_HEADER.index("Leistungsgruppe")] = "LG001"
            w.writerow(row)

    with grouping_csv.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(["IK", "KH-internes-Kennzeichen", "DRG", "Abteilungsart"])
        for i in range(10):
            w.writerow(["990000001", f"CASE-BA-{i:03d}", "F62C", "BA"])

    with lg_struct_csv.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(["IK", "Erfassungszeitraum", "Standortnummer", "Leistungsgruppe", "LG-Bezug", "Zugewiesen"])
        w.writerow(["990000001", "2025GJ", "990000101", "LG001", "1", "1"])

    out_dir = tmp_path / "out"
    run = run_collector(
        fall_csv, out_dir, grouping_csv, fixture_catalog_csv,
        beleg_catalog_csv=ba_csv, lg_structure_csv=lg_struct_csv,
        history_path=tmp_path / "h_ba.json",
    )
    lg = _read_parquet(out_dir / "site_lg_year.parquet")
    expected_vbr = 10 * round(synth.FIXTURE_CATALOG["F62C"]["vorhalte_br"] * 0.5, 4)
    assert lg.loc[0, "sum_vorhalte_br"] == pytest.approx(expected_vbr, abs=1e-3)
    struct = _read_parquet(out_dir / "site_lg_structure.parquet")
    assert struct["service_group_code"].tolist() == ["LG001"]

    memo = dpo_memo.render_dpo_memo(run.manifest, organization="Modellverbund Test")
    assert "Art. 9 Abs. 2 DSGVO" in memo and "§ 393 SGB V" in memo and "CASE-BA-000" not in memo


def test_dominance_rule_suppresses_single_outlier_and_few_positive_cases(tmp_path):
    """(1, 80%) + >=k positive-case dominance rule protects sum_icu_days & sum_ventilation_hours."""
    fall_csv = tmp_path / "fall_dom.csv"
    with fall_csv.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(synth.FALL_HEADER)

        def _add(idx: int, lg: str, icu: str, vent: str):
            row = [""] * len(synth.FALL_HEADER)
            row[synth.FALL_HEADER.index("IK")] = "990000001"
            row[synth.FALL_HEADER.index("Entlassender-Standort")] = "990000101"
            row[synth.FALL_HEADER.index("Entgeltbereich")] = "DRG"
            row[synth.FALL_HEADER.index("KH-internes-Kennzeichen")] = f"DOM-{idx:04d}"
            row[synth.FALL_HEADER.index("Aufnahmedatum")] = "202602010800"
            row[synth.FALL_HEADER.index("Entlassungsdatum")] = "202602101800"
            row[synth.FALL_HEADER.index("Leistungsgruppe")] = lg
            row[synth.FALL_HEADER.index("Verweildauer-Intensiv")] = icu
            row[synth.FALL_HEADER.index("Beatmungsstunden")] = vent
            w.writerow(row)

        seq = 0
        # LG001: 5 cases with 0 ICU/vent + 1 outlier with 15 ICU days & 420 vent hours -> both MUST be NULL
        for _ in range(5):
            seq += 1
            _add(seq, "LG001", "0", "0")
        seq += 1
        _add(seq, "LG001", "15", "420")

        # LG014: 5 cases with 10 vent hours + 1 outlier with 500 vent hours (500 > 80% of 550) -> vent NULL, ICU 0.0
        for _ in range(5):
            seq += 1
            _add(seq, "LG014", "0", "10")
        seq += 1
        _add(seq, "LG014", "0", "500")

        # LG064: 6 balanced ICU cases (3 ICU days, 20 vent hours each) -> both MUST be published (18.0 & 120)
        for _ in range(6):
            seq += 1
            _add(seq, "LG064", "3", "20")

    out_dir = tmp_path / "out_dom"
    run = run_collector(fall_csv, out_dir, history_path=tmp_path / "h_dom.json")
    assert "passed" in run.manifest["privacy_checks"]["metric_dominance_rule"]

    lg = _read_parquet(out_dir / "site_lg_year.parquet").set_index("service_group_code")
    # LG001: cell count published (6), but single-patient ICU & vent sums suppressed to NULL
    assert int(lg.loc["LG001", "case_count"]) == 6
    assert lg.loc["LG001", "sum_icu_days"] != lg.loc["LG001", "sum_icu_days"]  # NaN / NULL
    assert lg.loc["LG001", "sum_ventilation_hours"] != lg.loc["LG001", "sum_ventilation_hours"]

    # LG014: 6 positive vent cases, but one outlier >80% of total -> vent suppressed to NULL; zero ICU stays 0.0
    assert int(lg.loc["LG014", "case_count"]) == 6
    assert lg.loc["LG014", "sum_icu_days"] == pytest.approx(0.0)
    assert lg.loc["LG014", "sum_ventilation_hours"] != lg.loc["LG014", "sum_ventilation_hours"]

    # LG064: balanced >=k positive cases with max <=80% -> both sums published cleanly
    assert lg.loc["LG064", "sum_icu_days"] == pytest.approx(18.0)
    assert int(lg.loc["LG064", "sum_ventilation_hours"]) == 120

    memo = dpo_memo.render_dpo_memo(run.manifest, organization="Modellverbund Dominance")
    for token in ("(1, 80%)", "Art. 6 Abs. 4 DSGVO", "KDG", "DSG-EKD", "§ 203 StGB"):
        assert token in memo
