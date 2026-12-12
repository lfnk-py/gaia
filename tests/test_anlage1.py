import pandas as pd

from vektor_alloc import anlage1


def rules():
    return anlage1.rules_frame().set_index("service_group_code")


def test_snapshot_holds_the_61_active_leistungsgruppen():
    snapshot = anlage1.load_snapshot()
    codes = [g["service_group_code"] for g in snapshot["service_groups"]]
    assert len(codes) == 61 and not {"LG003", "LG016", "LG047", "LG065"} & set(codes)
    assert snapshot["fundstelle"].startswith("BGBl. 2026 I Nr. 228")
    assert not snapshot["warnings"]


def test_values_checked_against_the_statute():
    r = rules()
    assert r.loc["LG001", "min_specialist_fte"] == 3
    assert r.loc["LG001", "site_requirements"] == [{"min": 1, "any_of": ["LG064"]}]
    assert r.loc["LG011", "min_specialist_fte"] == 5
    assert r.loc["LG011", "site_quality"] == {"LG064": "Komplex"}
    assert r.loc["LG007", "site_requirements"] == [{"min": 1, "any_of": ["LG001", "LG014"]}]
    assert r.loc["LG013", "min_specialist_fte"] == 6   # three heart surgeons plus three cardiologists
    assert r.loc["LG061", "min_specialist_fte"] == 4   # the smaller of two staffing alternatives
    assert r.loc["LG062", "min_specialist_fte"] == 9
    assert not r.loc["LG062", "site_requirements_enforceable"]  # nested "two of ... or one of ..."
    assert {"min": 1, "any_of": ["LG039"]} in r.loc["LG042", "site_requirements"]
    assert r.loc["LG064", "site_requirements"] == [] and r.loc["LG064", "min_specialist_fte"] == 3
    for code in ("LG022", "LG043", "LG044", "LG045"):
        assert pd.isna(r.loc[code, "min_specialist_fte"]) and r.loc[code, "delegated_to_gba_directive"]


def test_specialist_counts_from_text():
    assert anlage1.parse_specialists(
        "Fünf FA Herzchirurgie und ein FA Thoraxchirurgie, mindestens Rufbereitschaft jederzeit oder "
        "drei FA Thoraxchirurgie und ein FA Herzchirurgie, mindestens Rufbereitschaft: jederzeit") == (4, True)
    assert anlage1.parse_specialists(
        "Drei FA Herzchirurgie sowie drei FA für Innere Medizin und Kardiologie, mindestens Rufbereitschaft: "
        "jederzeit") == (6, True)
    assert anlage1.parse_specialists(
        "Drei intensivmedizinisch erfahrene FA, mindestens Rufbereitschaft: jederzeit") == (3, True)
    assert anlage1.parse_specialists("") == (None, False)


def test_requirement_groups_from_text():
    pattern, names = anlage1.name_index()
    parsed = anlage1.parse_requirements(
        "LG Allgemeine Innere Medizin LG Intensivmedizin, Qualitätsanforderung Hochkomplex "
        "LG Interventionelle Kardiologie Mindestens eine der folgenden LG: LG Herzchirurgie oder "
        "LG Herzchirurgie – Kinder und Jugendliche", pattern, names)
    assert parsed["groups"] == [{"min": 1, "any_of": ["LG001"]}, {"min": 1, "any_of": ["LG064"]},
                                {"min": 1, "any_of": ["LG011"]}, {"min": 1, "any_of": ["LG021", "LG022"]}]
    assert parsed["quality"] == {"LG064": "Hochkomplex"}
    assert not parsed["nested"] and not parsed["unparsed"]


def test_site_requirement_gaps_of_a_portfolio():
    portfolio = pd.DataFrame({"site_id": ["S1", "S1", "S2", "S2"],
                              "service_group_code": ["LG023", "LG014", "LG001", "LG064"]})
    gaps = anlage1.site_requirement_gaps(portfolio)
    assert sorted(zip(gaps["site_id"], gaps["service_group_code"], gaps["missing_on_site"])) == [
        ("S1", "LG014", "LG064"), ("S1", "LG023", "LG001"), ("S1", "LG023", "LG064")]


def test_site_requirement_gaps_detects_icu_tier_shortfalls_without_double_reporting():
    portfolio = pd.DataFrame([
        {"site_id": "S1", "service_group_code": "LG011"},
        {"site_id": "S1", "service_group_code": "LG064"},
        {"site_id": "S1", "service_group_code": "LG001"},
        {"site_id": "S2", "service_group_code": "LG011"},
        {"site_id": "S2", "service_group_code": "LG064"},
        {"site_id": "S2", "service_group_code": "LG001"},
        {"site_id": "S3", "service_group_code": "LG011"},
        {"site_id": "S3", "service_group_code": "LG001"},
    ])
    gaps = anlage1.site_requirement_gaps(portfolio, site_icu_tiers={"S1": "Basis", "S2": "Komplex", "S3": None})
    assert gaps[gaps["site_id"] == "S1"]["missing_on_site"].tolist() == ["LG064 tier Komplex (site has Basis)"]
    assert gaps[gaps["site_id"] == "S2"]["missing_on_site"].tolist() == []
    s3_lg011 = gaps[(gaps["site_id"] == "S3") & (gaps["service_group_code"] == "LG011")]["missing_on_site"].tolist()
    assert s3_lg011 == ["LG064"]
