import json

import duckdb
import numpy as np
import pytest

from vektor_alloc import synth
from vektor_alloc.catalog import effective_weights
from vektor_alloc.edge.collector import (
    OUTPUT_COLUMNS, PrivacyCheckError, _catalog_select, _effective_weight_sql, load_mapping, run_collector,
    sha256_file,
)

K = 5
LG_KEYS = ["site_id", "data_year", "service_group_code", "care_setting"]
CARE = {"DRG": "INPATIENT", "HYB": "HYBRID_DRG", "BGD": "EXCLUDED"}


def read(out, name):
    return duckdb.sql(f"SELECT * FROM read_parquet('{(out / f'{name}.parquet').as_posix()}')").df()


def test_outputs_match_their_manifest_hashes(edge_run):
    for name, entry in edge_run["manifest"]["outputs"].items():
        assert sha256_file(edge_run["out"] / entry["file"]) == entry["sha256"]
        assert entry["rows"] == len(read(edge_run["out"], name))


def test_only_allow_listed_columns_and_no_patient_values_leave(edge_run, hospital_files):
    positions = [synth.FALL_HEADER.index(c) for c in synth.PII_COLUMNS]
    patient_values = {row[i] for row in hospital_files["rows"] for i in positions if row[i]}
    for name, columns in OUTPUT_COLUMNS.items():
        frame = read(edge_run["out"], name)
        assert list(frame.columns) == columns
        assert not set(frame.astype(str).to_numpy().ravel()) & patient_values, f"{name}.parquet"
        cells = {
            cell
            for line in (edge_run["out"] / f"{name}.csv").read_text(encoding="utf-8").splitlines()
            for cell in line.split(";")
        }
        assert not cells & patient_values, f"{name}.csv"


def test_every_published_cell_covers_at_least_k_cases(edge_run):
    lg = read(edge_run["out"], "site_lg_year")
    drg = read(edge_run["out"], "site_lg_drg_year")
    quarter = read(edge_run["out"], "site_quarter")
    assert (lg.loc[~lg["is_suppressed"], "case_count"] >= K).all()
    assert lg.loc[lg["is_suppressed"], ["case_count", "sum_vorhalte_br", "sum_los_days"]].isna().all().all()
    assert (drg["case_count"] >= K).all()
    assert (quarter.loc[~quarter["is_suppressed"], "case_count"] >= K).all()
    assert lg["is_suppressed"].any(), "the test data should exercise suppression"


def test_suppressed_cells_cannot_be_recovered_by_subtraction(edge_run, hospital_files):
    truth = hospital_files["truth"].assign(
        care_setting=lambda t: t["billing_area"].map(CARE),
        data_year=lambda t: t["discharge_date"].map(lambda d: d.year),
    )
    raw = truth.groupby(LG_KEYS).size().rename("n").reset_index()
    lg = read(edge_run["out"], "site_lg_year")
    merged = raw.merge(lg, on=LG_KEYS)
    assert len(merged) == len(raw) == len(lg)
    for _, group in merged.groupby(["site_id", "data_year", "care_setting"]):
        hidden = group.loc[group["is_suppressed"], "n"].sum()
        assert hidden == 0 or hidden >= K or group["n"].sum() < K
    published = merged[~merged["is_suppressed"]]
    assert (published["n"] == published["case_count"]).all()


def test_drg_detail_reconciles_with_lg_totals(edge_run):
    lg = read(edge_run["out"], "site_lg_year")
    drg = read(edge_run["out"], "site_lg_drg_year")
    sums = drg.groupby(LG_KEYS)[["case_count", "sum_vorhalte_br"]].sum().reset_index()
    published = lg[~lg["is_suppressed"]].merge(sums, on=LG_KEYS, suffixes=("", "_drg"))
    assert len(published) == (~lg["is_suppressed"]).sum()
    assert (published["case_count"] == published["case_count_drg"]).all()
    assert np.allclose(published["sum_vorhalte_br"].fillna(0), published["sum_vorhalte_br_drg"], atol=1e-3)
    assert set(drg["drg_code"]) - set(synth.FIXTURE_CATALOG) <= {"*OTHER*", "*UNGROUPED*"}


def test_vorhalte_sums_match_the_reference_implementation(edge_run, hospital_files):
    truth = hospital_files["truth"]
    inpatient = truth[(truth["billing_area"] == "DRG") & truth["drg_code"].notna()]
    weights = [
        effective_weights(synth.FIXTURE_CATALOG[r.drg_code], r.los, r.is_transfer)[0]
        for r in inpatient.itertuples()
    ]
    expected = inpatient.assign(vbr=weights).groupby(["site_id", "service_group_code"])["vbr"].sum()
    lg = read(edge_run["out"], "site_lg_year")
    got = lg[(lg["care_setting"] == "INPATIENT") & ~lg["is_suppressed"]].set_index(
        ["site_id", "service_group_code"])["sum_vorhalte_br"]
    common = got.index.intersection(expected.index)
    assert len(common) >= 5
    assert np.allclose(got[common], expected[common], atol=1e-3)


def test_weight_sql_matches_the_reference_on_every_branch(fixture_catalog_csv):
    """Every fixture DRG at stays of 1 to 40 days, transferred or not, in SQL and in Python."""
    con = duckdb.connect()
    con.execute(f"CREATE TABLE catalog AS {_catalog_select(fixture_catalog_csv)}")
    con.execute("CREATE TABLE cases (drg_code VARCHAR, los BIGINT, is_transfer BOOLEAN, care_setting VARCHAR)")
    combos = [(drg, los, transfer) for drg in synth.FIXTURE_CATALOG for los in range(1, 41) for transfer in (False, True)]
    con.executemany("INSERT INTO cases VALUES (?, ?, ?, 'INPATIENT')", combos)
    rows = con.execute(f"""
        SELECT c.drg_code, c.los, c.is_transfer, {_effective_weight_sql('vbr')}, {_effective_weight_sql('rdrg')}
        FROM cases c JOIN catalog k ON k.drg_code = c.drg_code
    """).fetchall()
    assert len(rows) == len(combos)
    for drg, los, transfer, vbr, rdrg in rows:
        expected = effective_weights(synth.FIXTURE_CATALOG[drg], los, transfer)
        assert (vbr, rdrg) == pytest.approx(expected), (drg, los, transfer)


def test_invalid_and_out_of_scope_rows_are_counted_not_exported(edge_run):
    accounting = edge_run["local"]["row_accounting"]
    assert accounting["rows_invalid"] == 2
    assert accounting["rows_out_of_scope_billing_area"] == 8
    assert accounting["rows_aggregated"] + 10 == accounting["rows_read"]
    exported = edge_run["manifest"]["data_quality"]["rows"]
    assert exported["rows_invalid"] == "<5"
    assert exported["rows_out_of_scope_billing_area"] == 10


def test_exported_manifest_holds_no_exact_small_patient_counts(edge_run):
    manifest = json.loads((edge_run["out"] / "manifest.json").read_text(encoding="utf-8"))

    def walk(value):
        if isinstance(value, dict):
            for item in value.values():
                yield from walk(item)
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            yield value

    for count in walk(manifest["data_quality"]):
        assert count == 0 or (count >= K and count % 5 == 0), count
    text = json.dumps(manifest)
    assert "share_of_cases_in_suppressed" not in text and "grain_diagnostics" not in text
    assert not (edge_run["out"] / "local_audit.json").exists()
    assert (edge_run["local_dir"] / "local_audit.json").exists()
    assert edge_run["local"]["grain_diagnostics"]["year x LG"]["cells"] > 0


def test_manifest_lists_patient_columns_as_not_read(edge_run):
    fall = edge_run["manifest"]["inputs"]["fall"]
    assert {"Versicherten-ID", "Geburtsjahr", "PLZ", "Wohnort", "Patientennummer", "Geschlecht"} <= set(
        fall["columns_present_not_read"])
    assert "KH-internes-Kennzeichen" in fall["columns_read"]  # read for the grouping join only


def test_missing_required_column_stops_the_run(tmp_path, hospital_files):
    lines = hospital_files["fall"].read_text(encoding="utf-8").splitlines()
    lines[0] = lines[0].replace("Leistungsgruppe", "LG")
    bad = tmp_path / "Fall.csv"
    bad.write_text("\n".join(lines), encoding="utf-8")
    with pytest.raises(ValueError, match="Leistungsgruppe"):
        run_collector(bad, tmp_path / "out")
    assert not (tmp_path / "out" / "manifest.json").exists()


def test_a_mis_mapped_site_column_is_refused(tmp_path, hospital_files):
    mapping = load_mapping()
    mapping["fall_columns"]["site_id"] = "IK-der-Krankenkasse"  # 9 digits, but thousands of values
    path = tmp_path / "mapping.json"
    path.write_text(json.dumps(mapping), encoding="utf-8")
    with pytest.raises(PrivacyCheckError, match="distinct sites"):
        run_collector(hospital_files["fall"], tmp_path / "out", mapping_path=path)
    assert not list((tmp_path / "out").glob("*.parquet"))
