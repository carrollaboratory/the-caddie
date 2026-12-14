"""gen-dbtmodel: warehouse names (gen-sqla names, lowercased), no tables for
abstract classes or their linking tables, a `cam` source whose schema comes
from a dbt var, and a models file with contracts for the same tables."""

from pathlib import Path

import pytest
import yaml

from caddie.dbtmodel import (
    DEFAULT_SOURCE_SCHEMA,
    generate_dbt_models,
    generate_dbt_sources,
    main,
)

SCHEMA = str(Path(__file__).parent / "fixtures" / "mini_cam.yaml")


@pytest.fixture(scope="module")
def source():
    return generate_dbt_sources(SCHEMA)["sources"][0]


@pytest.fixture(scope="module")
def tables(source):
    return {t["name"]: t for t in source["tables"]}


@pytest.fixture(scope="module")
def models():
    return {m["name"]: m for m in generate_dbt_models(SCHEMA)["models"]}


def columns(table):
    return {c["name"]: c.get("data_tests", []) for c in table["columns"]}


def test_source_name_and_schema_var(source):
    assert source["name"] == "cam"
    assert source["schema"] == "{{ var('cam_schema', 'dev_include_access') }}"
    assert source["schema"] == DEFAULT_SOURCE_SCHEMA


def test_schema_can_be_omitted():
    source = generate_dbt_sources(SCHEMA, source_schema=None)["sources"][0]
    assert "schema" not in source


def test_tables_are_lowercased_gen_sqla_names(tables):
    assert sorted(tables) == [
        "accesspolicy",
        "activitydefinition",
        "encounterdefinition",
        "encounterdefinition_activity_definition_id",
        "investigator",
        "study",
        "study_external_id",
        "study_principal_investigator",
        "study_program",
    ]


def test_no_tables_for_abstract_classes_or_their_linking_tables(tables):
    assert not {"any", "record", "record_external_id"} & set(tables)


def test_abstract_tables_can_be_included():
    source = generate_dbt_sources(SCHEMA, include_abstract=True)["sources"][0]
    names = {t["name"] for t in source["tables"]}
    assert {"record", "record_external_id"} <= names


def test_columns_are_lowercase_and_unquoted(tables):
    link = tables["encounterdefinition_activity_definition_id"]
    assert list(columns(link)) == [
        "encounterdefinition_encounter_definition_id",
        "activity_definition_id_activity_definition_id",
    ]
    for table in tables.values():
        for name in columns(table):
            assert name == name.lower() and '"' not in name


def test_relationships_use_warehouse_names(tables):
    tests = columns(tables["study_program"])["study_study_id"]
    assert "not_null" in tests
    assert {
        "relationships": {
            "arguments": {
                "to": "source('cam', 'study')",
                "field": "study_id",
                "column_name": "study_study_id",
            }
        }
    } in tests


def test_composite_key_uses_warehouse_names(tables):
    assert tables["study_program"]["data_tests"] == [
        {
            "dbt_utils.unique_combination_of_columns": {
                "arguments": {"combination_of_columns": ["study_study_id", "program"]}
            }
        }
    ]


def test_enum_and_curie_tests(tables):
    assert {
        "accepted_values": {"arguments": {"values": ["DUO:0000004", "DUO:0000006"]}}
    } in columns(tables["accesspolicy"])["data_use_permission"]
    assert "uri_or_curie_format" in columns(tables["study_program"])["program"]


def test_single_slot_unique_key_becomes_column_unique(tables):
    """Regression: columns used to be named '"name"' (quoted), so the
    unique_keys lookup by slot name never matched."""
    assert "unique" in columns(tables["activitydefinition"])["name"]


def test_no_legacy_tests_key(tables, models):
    for entry in [*tables.values(), *models.values()]:
        assert "tests" not in entry
        assert all("tests" not in c for c in entry["columns"])


def test_data_types(tables):
    types = {
        (t, c["name"]): c["data_type"] for t, x in tables.items() for c in x["columns"]
    }
    assert types[("accesspolicy", "data_use_permission")] == "text"  # enum
    assert types[("study_program", "program")] == "text"  # uriorcurie
    assert types[("study", "access_policy_id")] == "text"  # FK to a text id
    assert types[("investigator", "id")] == "integer"  # generated int PK
    assert types[("study_principal_investigator", "principal_investigator_id")] == (
        "integer"  # FK to an integer PK
    )
    assert types[("study", "budget")] == "double precision"


def test_models_mirror_sources(tables, models):
    assert list(models) == list(tables)
    for name, model in models.items():
        assert model["config"] == {"contract": {"enforced": True}}
        assert model["description"] == tables[name]["description"]
        assert [c["name"] for c in model["columns"]] == [
            c["name"] for c in tables[name]["columns"]
        ]
        assert all(c["data_type"] for c in model["columns"])


def test_models_relationships_use_ref(models):
    tests = columns(models["study_program"])["study_study_id"]
    assert {
        "relationships": {
            "arguments": {
                "to": "ref('study')",
                "field": "study_id",
                "column_name": "study_study_id",
            }
        }
    } in tests


def test_cli_writes_sources_and_models(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert main(["--schema", SCHEMA]) == 0
    out = tmp_path / "project/dbt"
    assert sorted(p.name for p in out.iterdir()) == [
        "mini_cam_models.yml",
        "mini_cam_sources.yml",
    ]
    sources = yaml.safe_load((out / "mini_cam_sources.yml").read_text())
    models = yaml.safe_load((out / "mini_cam_models.yml").read_text())
    assert sources["sources"][0]["name"] == "cam"
    assert models["models"][0]["config"]["contract"]["enforced"] is True


def test_cli_empty_source_schema_omits_it(tmp_path):
    assert (
        main(["--schema", SCHEMA, "--output-dir", str(tmp_path), "--source-schema", ""])
        == 0
    )
    sources = yaml.safe_load((tmp_path / "mini_cam_sources.yml").read_text())
    assert "schema" not in sources["sources"][0]
