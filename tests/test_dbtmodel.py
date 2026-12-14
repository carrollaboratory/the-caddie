"""gen-dbtmodel: warehouse names (gen-sqla names, lowercased), no tables for
abstract classes or their linking tables, and a `cam` source whose schema
comes from a dbt var."""

from pathlib import Path

import pytest
import yaml

from caddie.dbtmodel import DEFAULT_SOURCE_SCHEMA, generate_dbt_sources, main

SCHEMA = str(Path(__file__).parent / "fixtures" / "mini_cam.yaml")


@pytest.fixture(scope="module")
def source():
    return generate_dbt_sources(SCHEMA)["sources"][0]


@pytest.fixture(scope="module")
def tables(source):
    return {t["name"]: t for t in source["tables"]}


def columns(table):
    return {c["name"]: c.get("tests", []) for c in table["columns"]}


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
        "study",
        "study_external_id",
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
    assert tables["study_program"]["tests"] == [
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


def test_cli_writes_schema_stem_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert main(["--schema", SCHEMA, "--output", "."]) == 0
    written = yaml.safe_load((tmp_path / "project/dbt/mini_cam.yml").read_text())
    assert written["sources"][0]["name"] == "cam"


def test_cli_empty_source_schema_omits_it(tmp_path):
    out = tmp_path / "out.yml"
    assert main(["--schema", SCHEMA, "--output", str(out), "--source-schema", ""]) == 0
    assert "schema" not in yaml.safe_load(out.read_text())["sources"][0]
