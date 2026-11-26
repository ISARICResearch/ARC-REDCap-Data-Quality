#!/usr/bin/env python3
"""Run ARC-aligned data-quality checks on a REDCap project and report by DAG.

The script reads project metadata and records through the REDCap API. Rules are
only activated when every required ARC variable is present in the selected
data dictionary. Reports contain queries only; no patient-level dataset is
written to disk.
"""

from __future__ import annotations

import argparse
import csv
import getpass
import io
import os
import re
import sys
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Callable, Iterable
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


CORE_REQUIRED_FIELDS = (
    "subjid",
    "demog_sex",
    "demog_calcage_days",
    "pres_adm",
    "pres_date",
)

# Outcome completeness is delayed until this many days after presentation.
OUTCOME_COMPLETENESS_DELAY_DAYS = 28

RECORD_ID_DEFAULT = "subjid"
DAG_FIELD = "redcap_data_access_group"
CONTEXT_FIELDS = (
    "redcap_event_name",
    "redcap_repeat_instrument",
    "redcap_repeat_instance",
)


@dataclass(frozen=True)
class Rule:
    rule_id: str
    dimension: str
    description: str
    required_fields: tuple[str, ...]
    scope: str  # "participant" or "row"
    check: Callable[[dict, dict], list[dict]]


def _text(value: object) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _nonblank(value: object) -> bool:
    return _text(value) not in {"", "nan", "NaN", "None"}


def _parse_date(value: object) -> date | None:
    raw = _text(value)
    if not raw:
        return None
    raw = raw.split(" ", 1)[0]
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%d/%m/%Y", "%m/%d/%Y", "%d-%m-%Y", "%m-%d-%Y"):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            pass
    return None


def _number(value: object) -> float | None:
    raw = _text(value).replace(",", "")
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def _query(rule: Rule, context: dict, field: str, value: object, message: str) -> dict:
    return {
        "rule_id": rule.rule_id,
        "dimension": rule.dimension,
        "DAG": context.get("_dag", ""),
        "record_id": context.get("_record_id", ""),
        "event_name": context.get("redcap_event_name", ""),
        "repeat_instrument": context.get("redcap_repeat_instrument", ""),
        "repeat_instance": context.get("redcap_repeat_instance", ""),
        "field": field,
        "value": _text(value),
        "query": message,
    }


def _check_required(rule: Rule, participant: dict, context: dict) -> list[dict]:
    field = rule.required_fields[0]
    value = participant.get(field, "")
    if _nonblank(value):
        return []
    return [_query(rule, context, field, value, f"Please verify this core field. {field} is blank for this participant.")]


def _required_check_for(rule_holder: dict[str, Rule]) -> Callable[[dict, dict], list[dict]]:
    """Create a two-argument rule callback that resolves its rule after setup."""
    def check(participant: dict, context: dict) -> list[dict]:
        return _check_required(rule_holder["rule"], participant, context)
    return check


def _date_order_check(earlier: str, later: str, description: str) -> Callable[[dict, dict], list[dict]]:
    def check(data: dict, context: dict) -> list[dict]:
        first, second = _parse_date(data.get(earlier)), _parse_date(data.get(later))
        if first and second and first > second:
            return [_query(_active_rule, context, later, data.get(later), description)]
        return []

    # Bound when the rule catalog is built; this avoids duplicating rule logic.
    _active_rule = None
    check._bind_rule = lambda rule: _set_rule(rule)  # type: ignore[attr-defined]

    def _set_rule(rule: Rule) -> None:
        nonlocal _active_rule
        _active_rule = rule

    return check


def _build_rules() -> list[Rule]:
    """Rule catalog.

    ADD NEW RULES HERE
    ------------------
    1. Write a check(data, context) function returning a list of query dicts.
       `data` is a participant-level dict for scope="participant" and one
       REDCap event/repeat row for scope="row".
    2. Add a Rule below with a unique ID, the ARC variable names it needs,
       and the correct scope. The runner skips it automatically if any
       required variable is absent from the data dictionary.
    3. Use _query(rule, context, field, value, message) to format each issue.

    Template:
        def check_example(data, context):
            if ...:
                return [_query(rule, context, "arc_variable", value,
                               "Plain-language query for the site.")]
            return []
        rules.append(Rule("G99", "Consistency", "Short description",
                          ("arc_variable",), "participant", check_example))
    """

    rules: list[Rule] = []

    # Completeness is split into one-field rules. This means a field removed
    # from a particular CRF skips only its own check and never raises an error.
    for field in CORE_REQUIRED_FIELDS:
        rule_holder: dict[str, Rule] = {}
        rule = Rule(
            f"C-{field.upper()}",
            "Completeness",
            f"Core field {field} is present",
            (field,),
            "participant",
            _required_check_for(rule_holder),
        )
        rule_holder["rule"] = rule
        rules.append(rule)

    # Outcome fields are only required once 28 days have elapsed since presentation.
    # Keep these as separate rules so a blank outcome and a blank outcome date
    # produce clear, field-specific queries.
    for field in ("outco_outcome", "outco_date"):
        holder: dict[str, Rule] = {}

        def make_delayed_outcome_check(target: str, bound: dict[str, Rule]) -> Callable[[dict, dict], list[dict]]:
            def check(participant: dict, context: dict) -> list[dict]:
                presentation_date = _parse_date(participant.get("pres_date"))
                if presentation_date is None:
                    return []
                days_since_presentation = (date.today() - presentation_date).days
                if days_since_presentation >= OUTCOME_COMPLETENESS_DELAY_DAYS and not _nonblank(participant.get(target)):
                    return [_query(
                        bound["rule"], context, target, participant.get(target),
                        f"At least {OUTCOME_COMPLETENESS_DELAY_DAYS} days have elapsed since presentation, but {target} is blank; please verify or update the record.",
                    )]
                return []
            return check

        outcome_rule = Rule(
            f"C-{field.upper()}", "Completeness",
            f"{field} is present after {OUTCOME_COMPLETENESS_DELAY_DAYS} days from presentation",
            ("pres_date", field), "participant", make_delayed_outcome_check(field, holder),
        )
        holder["rule"] = outcome_rule
        rules.append(outcome_rule)

    def add_date_order(rule_id: str, earlier: str, later: str, message: str, scope: str = "participant") -> None:
        checker = _date_order_check(earlier, later, message)
        rule = Rule(rule_id, "Consistency", message, (earlier, later), scope, checker)
        checker._bind_rule(rule)  # type: ignore[attr-defined]
        rules.append(rule)

    add_date_order(
        "G01A", "pres_onsetdate", "pres_consultdate",
        "First clinical consultation is before symptom onset; please verify the dates.",
    )
    add_date_order(
        "G01B", "pres_onsetdate", "pres_date",
        "Admission/presentation is before symptom onset; please verify the dates.",
    )
    add_date_order(
        "G01C", "pres_consultdate", "pres_date",
        "Admission/presentation is before the first clinical consultation; please verify the dates.",
    )
    add_date_order(
        "G02", "demog_birthdate", "pres_date",
        "Date of birth is after the admission/presentation date; please verify the dates.",
    )
    add_date_order(
        "G03", "readm_prev_date", "pres_date",
        "Previous-facility presentation is after the current admission; please verify the dates.",
    )
    add_date_order(
        "G04", "crito_icu_date", "crito_icu_disdate",
        "First ICU discharge is before first ICU admission; please verify the dates.",
    )
    add_date_order(
        "G05", "medi_medstartdate", "medi_medenddate",
        "Medication stop date is before medication start date; please verify the dates.", "row",
    )
    add_date_order(
        "G06", "pres_date", "follow_date",
        "Follow-up date is before the admission/presentation date; please verify the dates.", "row",
    )
    add_date_order(
        "G07", "follow_outcome_date", "follow_date",
        "Outcome date is after the follow-up assessment date; please verify the dates.", "row",
    )
    add_date_order(
        "G16", "pres_date", "outco_date",
        "Outcome date is before the admission/presentation date; please verify the dates.",
    )
    add_date_order(
        "G17", "pres_date", "daily_date",
        "Daily assessment date is before the admission/presentation date; please verify the dates.", "row",
    )
    add_date_order(
        "G19", "daily_date", "outco_date",
        "Daily assessment date is after the outcome date; please verify the dates.", "row",
    )

    def check_age_date(data: dict, context: dict) -> list[dict]:
        if _text(data.get("demog_birthknow")) != "1":
            return []
        birth, admission = _parse_date(data.get("demog_birthdate")), _parse_date(data.get("pres_date"))
        age_days = _number(data.get("demog_calcage_days"))
        if birth and admission and age_days is not None:
            calculated_days = (admission - birth).days
            if calculated_days >= 0 and abs(calculated_days - age_days) > 1:
                return [_query(rule_age_date, context, "demog_calcage_days", data.get("demog_calcage_days"),
                               "Calculated age in days does not agree with date of birth and admission date; please verify.")]
        return []

    rule_age_date = Rule(
        "G18", "Consistency", "Calculated age agrees with dates of birth and admission",
        ("demog_birthknow", "demog_birthdate", "pres_date", "demog_calcage_days"), "participant", check_age_date,
    )
    rules.append(rule_age_date)

    def check_bp(data: dict, context: dict) -> list[dict]:
        systolic, diastolic = _number(data.get("vital_systolicbp")), _number(data.get("vital_diastolicbp"))
        if systolic is not None and diastolic is not None and systolic <= diastolic:
            return [_query(rule_bp, context, "vital_systolicbp", data.get("vital_systolicbp"),
                           "Systolic blood pressure is not greater than diastolic blood pressure; please verify the reading.")]
        return []

    rule_bp = Rule(
        "G08", "Clinical plausibility", "Systolic blood pressure exceeds diastolic pressure",
        ("vital_systolicbp", "vital_diastolicbp"), "row", check_bp,
    )
    rules.append(rule_bp)

    def check_icu_duration(data: dict, context: dict) -> list[dict]:
        admission = _parse_date(data.get("crito_icu_date"))
        discharge = _parse_date(data.get("crito_icu_disdate"))
        duration = _number(data.get("crito_icu_dur"))
        if admission and discharge and duration is not None and duration >= 0:
            elapsed = (discharge - admission).days
            # Calendar-day counts can differ by one depending on the protocol.
            # Only flag an obvious mismatch greater than one day.
            if elapsed >= 0 and abs(elapsed - duration) > 1:
                return [_query(rule_icu_duration, context, "crito_icu_dur", data.get("crito_icu_dur"),
                               "Recorded first ICU duration does not match the admission and discharge dates; please verify.")]
        return []

    rule_icu_duration = Rule(
        "G09", "Consistency", "First ICU duration agrees with ICU dates",
        ("crito_icu_date", "crito_icu_disdate", "crito_icu_dur"), "participant", check_icu_duration,
    )
    rules.append(rule_icu_duration)

    def check_med_ongoing(data: dict, context: dict) -> list[dict]:
        ongoing = _text(data.get("medi_medongoing"))
        end_date = data.get("medi_medenddate")
        if ongoing == "1" and _nonblank(end_date):
            return [_query(rule_med_ongoing, context, "medi_medenddate", end_date,
                           "Therapy is marked ongoing but has a stop date; please verify.")]
        return []

    rules.append(Rule(
        "G10", "Consistency", "Ongoing medication has no stop date",
        ("medi_medongoing", "medi_medenddate"), "row", check_med_ongoing,
    ))
    rule_med_ongoing = rules[-1]

    def check_icu_ongoing(data: dict, context: dict) -> list[dict]:
        ongoing = _text(data.get("crito_icu_ongoing"))
        discharge = data.get("crito_icu_disdate")
        if ongoing == "1" and _nonblank(discharge):
            return [_query(rule_icu_ongoing, context, "crito_icu_disdate", discharge,
                           "Patient is marked as still in ICU but an ICU discharge date is recorded; please verify.")]
        return []

    rules.append(Rule(
        "G11", "Consistency", "Ongoing ICU admission has no discharge date",
        ("crito_icu_ongoing", "crito_icu_disdate"), "participant", check_icu_ongoing,
    ))
    rule_icu_ongoing = rules[-1]

    def check_outcome_ongoing(data: dict, context: dict) -> list[dict]:
        outcome = _text(data.get("outco_outcome"))
        if outcome in {"1", "4", "6"}:  # Discharged alive, death, or discharge against advice.
            for field in ("inter_suppleo2_ongoing", "inter_nivent_ongoing", "inter_invent_ongoing", "crito_icu_ongoing"):
                if _text(data.get(field)) == "1":
                    return [_query(rule_outcome_ongoing, context, field, data.get(field),
                                   "Final outcome is recorded while this intervention/admission is marked ongoing; please verify.")]
        return []

    outcome_fields = ("outco_outcome", "inter_suppleo2_ongoing", "inter_nivent_ongoing", "inter_invent_ongoing", "crito_icu_ongoing")
    rules.append(Rule(
        "G12", "Consistency", "Final outcome agrees with ongoing care fields",
        outcome_fields, "participant", check_outcome_ongoing,
    ))
    rule_outcome_ongoing = rules[-1]

    # Explicit pairs are safer than guessing relationships from labels.
    for source, detail in (
        ("inclu_testreason", "inclu_testreason_otth"),
        ("pres_adm_reas", "pres_adm_reasoth"),
        ("readm_prev_reastrans", "readm_prev_reastrans_oth"),
        ("demog_sex", "demog_sex_oth"),
        ("demog_gender", "demog_gender_oth"),
    ):
        rule_id = f"G14-{source}"
        # Bind each closure to its own field pair and Rule object.
        holder: dict[str, Rule] = {}

        def make_other_check(src: str, dst: str, bound: dict[str, Rule]) -> Callable[[dict, dict], list[dict]]:
            def check(data: dict, context: dict) -> list[dict]:
                if _text(data.get(src)) == "88" and not _nonblank(data.get(dst)):
                    return [_query(bound["rule"], context, dst, data.get(dst),
                                   f"'{src}' is coded as Other, but {dst} is blank; please verify or provide the detail.")]
                return []
            return check

        rule = Rule(rule_id, "Consistency", f"Other response {source} has a detail", (source, detail), "participant", make_other_check(source, detail, holder))
        holder["rule"] = rule
        rules.append(rule)

    # Duplicate participant identifiers across REDCap records are a query.
    def check_duplicate_pin(data: dict, context: dict) -> list[dict]:
        return []  # Evaluated across participants by the runner.

    rules.append(Rule("G15", "Consistency", "Participant PIN is unique", ("subjid",), "participant", check_duplicate_pin))

    return rules


def _api_post(api_url: str, token: str, fields: dict[str, str]) -> str:
    payload = {"token": token, **fields}
    request = Request(api_url, data=urlencode(payload).encode("utf-8"), headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urlopen(request, timeout=120) as response:
            body = response.read().decode("utf-8-sig")
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:500]
        raise RuntimeError(f"REDCap API returned HTTP {exc.code}: {detail}") from None
    except URLError as exc:
        raise RuntimeError(f"Could not connect to the REDCap API: {exc.reason}") from None
    if body.lstrip().startswith("ERROR") or "ERROR: You do not have" in body:
        raise RuntimeError(f"REDCap API error: {body[:500]}")
    return body


def _read_csv(text: str) -> list[dict[str, str]]:
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        raise RuntimeError("The REDCap API returned an empty CSV response.")
    return [{_text(k): _text(v) for k, v in row.items() if k is not None} for row in reader]


def _dictionary_names(metadata: list[dict[str, str]]) -> set[str]:
    return {row.get("field_name", "") for row in metadata if row.get("field_name")}


def _read_local_dictionary(path: Path) -> set[str]:
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if not reader.fieldnames:
            raise RuntimeError(f"Dictionary is empty: {path}")
        candidates = ("Variable / Field Name", "field_name", "Variable")
        col = next((name for name in candidates if name in reader.fieldnames), None)
        if not col:
            raise RuntimeError("Dictionary must include 'Variable / Field Name' or 'field_name'.")
        return {_text(row.get(col)) for row in reader if _text(row.get(col))}


def _safe_name(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", value).strip("._-")
    return cleaned[:80] or "No_DAG"


def _choose_participant(rows: list[dict], fields: Iterable[str]) -> dict:
    result = {}
    for field in fields:
        result[field] = next((_text(row.get(field)) for row in rows if _nonblank(row.get(field))), "")
    return result


def _context_for(record_id: str, rows: list[dict], dag: str) -> dict:
    context = {"_record_id": record_id, "_dag": dag}
    for key in CONTEXT_FIELDS:
        context[key] = next((_text(row.get(key)) for row in rows if _nonblank(row.get(key))), "")
    return context


def _write_csv(path: Path, rows: list[dict], columns: list[str]) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def run(api_url: str, token: str, output_dir: Path, local_dictionary: Path | None, record_id_field: str) -> None:
    metadata_text = _api_post(api_url, token, {"content": "metadata", "format": "csv"})
    metadata = _read_csv(metadata_text)
    if not metadata or "field_name" not in metadata[0]:
        raise RuntimeError("Could not read REDCap metadata field names from the API response.")

    api_fields = _dictionary_names(metadata)
    dictionary_fields = api_fields
    dictionary_source = "REDCap API metadata"
    if local_dictionary:
        # A stale dictionary cannot activate a rule for a field that the
        # current REDCap project metadata no longer contains.
        dictionary_fields = _read_local_dictionary(local_dictionary).intersection(api_fields)
        dictionary_source = str(local_dictionary)

    record_field = record_id_field.strip() or RECORD_ID_DEFAULT
    if record_field not in _dictionary_names(metadata):
        # The REDCap record ID may differ from the ARC PIN variable. Metadata's
        # first field is used as a fallback and can be overridden by the user.
        record_field = metadata[0].get("field_name", RECORD_ID_DEFAULT)
    if record_field not in _dictionary_names(metadata):
        raise RuntimeError("Could not determine the REDCap record ID field. Pass --record-id-field.")

    rules = _build_rules()
    active_rules = [rule for rule in rules if all(name in dictionary_fields for name in rule.required_fields)]
    skipped = []
    for rule in rules:
        missing = [name for name in rule.required_fields if name not in dictionary_fields]
        if missing:
            skipped.append({
                "rule_id": rule.rule_id,
                "dimension": rule.dimension,
                "description": rule.description,
                "missing_dictionary_fields": ";".join(missing),
                "status": "Skipped: required field not in data dictionary",
            })

    # Export only fields required by active rules, plus the record identifier.
    # This keeps the API payload and the in-memory data extract small.
    fields_to_export = sorted({
        name for rule in active_rules for name in rule.required_fields
        if name in dictionary_fields and name in api_fields
    })
    if record_field not in fields_to_export:
        fields_to_export.append(record_field)
    records_text = _api_post(api_url, token, {
        "content": "record",
        "type": "flat",
        "format": "csv",
        "rawOrLabel": "raw",
        "rawOrLabelHeaders": "raw",
        "exportCheckboxLabel": "false",
        "dateFormat": "YMD",
        "fields[0]": record_field,
        **{f"fields[{i + 1}]": field for i, field in enumerate(fields_to_export) if field != record_field},
        "exportDataAccessGroups": "true",
    })
    data_rows = _read_csv(records_text)

    dag_names = {row.get(DAG_FIELD, "") for row in data_rows}
    if data_rows and DAG_FIELD not in data_rows[0]:
        dag_names = {""}
    participants: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for row in data_rows:
        rid = _text(row.get(record_field))
        if not rid:
            continue
        dag = _text(row.get(DAG_FIELD)) or "No_DAG"
        participants[(dag, rid)].append(row)

    queries_by_dag: dict[str, list[dict]] = defaultdict(list)
    pin_to_records: dict[tuple[str, str], set[str]] = defaultdict(set)
    participant_values: dict[tuple[str, str], dict] = {}
    for (dag, rid), rows in participants.items():
        # Participant-level queries intentionally omit event context because
        # their values may have been found across several exported events.
        context = {"_record_id": rid, "_dag": dag}
        participant = _choose_participant(rows, dictionary_fields)
        participant_values[(dag, rid)] = participant
        if "subjid" in participant and _nonblank(participant.get("subjid")):
            pin_to_records[(dag, _text(participant["subjid"]))].add(rid)

        for rule in active_rules:
            if rule.rule_id == "G15":
                continue
            if rule.scope == "participant":
                results = rule.check(participant, context)
                queries_by_dag[dag].extend(results)
            else:
                for row in rows:
                    row_context = {**context, **{k: row.get(k, "") for k in CONTEXT_FIELDS}}
                    row_data = {**participant, **row}
                    queries_by_dag[dag].extend(rule.check(row_data, row_context))

    duplicate_rule = next((rule for rule in active_rules if rule.rule_id == "G15"), None)
    if duplicate_rule:
        for (dag, pin), record_ids in pin_to_records.items():
            if len(record_ids) > 1:
                for rid in sorted(record_ids):
                    context = {"_record_id": rid, "_dag": dag}
                    queries_by_dag[dag].append(_query(
                        duplicate_rule, context, "subjid", pin,
                        "Participant PIN is used on more than one REDCap record; please verify the records and identifiers.",
                    ))

    output_dir.mkdir(parents=True, exist_ok=True)
    query_columns = ["rule_id", "dimension", "DAG", "record_id", "event_name", "repeat_instrument", "repeat_instance", "field", "value", "query"]
    summaries = []
    all_dags = sorted(set(queries_by_dag) | {dag or "No_DAG" for dag in dag_names} | {dag for dag, _ in participants})
    used_filenames: set[str] = set()
    for dag in all_dags:
        safe_dag = _safe_name(dag)
        filename = f"queries_DAG_{safe_dag}.csv"
        suffix = 2
        while filename.casefold() in used_filenames:
            filename = f"queries_DAG_{safe_dag}_{suffix}.csv"
            suffix += 1
        used_filenames.add(filename.casefold())
        dag_queries = queries_by_dag.get(dag, [])
        _write_csv(output_dir / filename, dag_queries, query_columns)
        summaries.append({
            "DAG": dag,
            "participant_records": sum(1 for d, _ in participants if d == dag),
            "query_count": len(dag_queries),
            "query_file": filename,
        })

    summary_columns = ["DAG", "participant_records", "query_count", "query_file"]
    _write_csv(output_dir / "summary_by_DAG.csv", summaries, summary_columns)
    _write_csv(output_dir / "skipped_rules.csv", skipped,
               ["rule_id", "dimension", "description", "missing_dictionary_fields", "status"])
    run_info = [
        {"item": "dictionary_source", "value": dictionary_source},
        {"item": "record_id_field", "value": record_field},
        {"item": "active_rules", "value": str(len(active_rules))},
        {"item": "skipped_rules", "value": str(len(skipped))},
        {"item": "records_with_data", "value": str(len(participants))},
        {"item": "data_rows", "value": str(len(data_rows))},
        {"item": "dag_field", "value": DAG_FIELD},
    ]
    _write_csv(output_dir / "run_info.csv", run_info, ["item", "value"])

    print(f"Reports written to: {output_dir.resolve()}")
    print(f"DAGs found: {len(all_dags)} | Active rules: {len(active_rules)} | Skipped rules: {len(skipped)}")
    print("Patient-level data were processed in memory and were not written to disk.")


def main() -> int:
    parser = argparse.ArgumentParser(description="Run ARC-aligned REDCap data-quality queries and create one report per DAG.")
    parser.add_argument("--api-url", help="REDCap API endpoint URL (for example, https://redcap.example.org/api/)")
    parser.add_argument("--dictionary", type=Path, help="Optional BRIDGE/REDCap data dictionary CSV used to gate rules")
    parser.add_argument("--record-id-field", default=RECORD_ID_DEFAULT, help=f"REDCap record ID field (default: {RECORD_ID_DEFAULT})")
    parser.add_argument("--output", type=Path, default=Path(f"dq_reports_{date.today().isoformat()}"), help="Output directory for site reports")
    args = parser.parse_args()

    api_url = args.api_url or input("REDCap API URL: ").strip()
    token = os.environ.get("REDCAP_API_TOKEN") or getpass.getpass("REDCap API token (input hidden): ").strip()
    if not api_url:
        print("Error: a REDCap API URL is required.", file=sys.stderr)
        return 2
    if not token:
        print("Error: a REDCap API token is required.", file=sys.stderr)
        return 2
    if not api_url.lower().startswith("https://"):
        print("Error: use the HTTPS REDCap API endpoint.", file=sys.stderr)
        return 2
    if args.dictionary and not args.dictionary.is_file():
        print(f"Error: dictionary file not found: {args.dictionary}", file=sys.stderr)
        return 2

    try:
        run(api_url, token, args.output, args.dictionary, args.record_id_field)
    except RuntimeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"Error: could not write reports: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
