# ARC REDCap Data Quality Checks

This starter tool runs general data-quality checks against a REDCap project created from an ARC/BRIDGE data dictionary. It reads the project's dictionary and data through the REDCap API, activates only rules whose required variables are present, and writes query reports grouped by REDCap Data Access Group (DAG).

## What it produces

- `queries_DAG_<name>.csv`: site-ready queries for one DAG. Each row includes the record, event/repeating-instance context, field, observed value, and query text.
- `summary_by_DAG.csv`: record and query counts for each DAG.
- `skipped_rules.csv`: rules not run because at least one required field was absent from the dictionary. Missing variables are recorded here and do not cause runtime errors.
- `run_info.csv`: dictionary source, record ID field, and run counts. It contains no API token.

The script processes participant data in memory and does not save a copy of the exported dataset. API credentials are sent only to the configured REDCap API endpoint over HTTPS. Use an API token with permission to export project metadata, records, and DAG information. The account's existing REDCap permissions still determine which records it can access.

## Run it

Python 3.10 or newer is recommended. The script uses only the Python standard library.

```powershell
python .\redcap_arc_data_quality.py --api-url https://redcap.example.org/api/
```

The script prompts for the API token without displaying it. For unattended runs, set `REDCAP_API_TOKEN` through your environment's secure secret store before launching the script.

Optional arguments:

```text
--dictionary PATH       Use a downloaded BRIDGE/REDCap data dictionary as the rule gate.
--record-id-field NAME  Override the REDCap record ID field (default: subjid).
--output PATH           Choose the output folder.
```

Without `--dictionary`, the current REDCap metadata returned by the API is the authoritative data dictionary. Supplying `--dictionary` is useful when you want rule activation to match a particular downloaded dictionary snapshot. The API still supplies the field definitions and data values.

## Current rule set

The catalog below describes what this version of the script checks. A rule runs only when **every variable listed for it is present in the selected data dictionary**. If a required variable is absent, the rule is listed in `skipped_rules.csv` and is not evaluated. Checks generally compare values only when those values are populated; the completeness rules are the exception.

### Completeness

| Rule | Variables required | Check |
|---|---|---|
| `C-SUBJID` | `subjid` | Reports a blank participant identifier. |
| `C-DEMOG_SEX` | `demog_sex` | Reports a blank sex field. |
| `C-DEMOG_CALCAGE_DAYS` | `demog_calcage_days` | Reports a blank calculated age in days. |
| `C-PRES_ADM` | `pres_adm` | Reports a blank admission/presentation status. |
| `C-PRES_DATE` | `pres_date` | Reports a blank admission/presentation date. |
| `C-OUTCO_OUTCOME` | `pres_date`, `outco_outcome` | Reports a blank outcome only after at least 28 days have elapsed since `pres_date`. |
| `C-OUTCO_DATE` | `pres_date`, `outco_date` | Reports a blank outcome date only after at least 28 days have elapsed since `pres_date`. |

The 28-day interval is calculated from the presentation date to the date the script is run. If `pres_date` is blank or cannot be parsed, the two delayed outcome checks do not raise a query. The delay is configured by `OUTCOME_COMPLETENESS_DELAY_DAYS` near the top of the script.

The completeness checks are participant-level: the script searches across exported events for a nonblank value, rather than reporting the same missing field on every event row.

### Date order and age checks

| Rule | Variables required | Check |
|---|---|---|
| `G01A` | `pres_onsetdate`, `pres_consultdate` | Flags first clinical consultation before symptom onset. |
| `G01B` | `pres_onsetdate`, `pres_date` | Flags admission/presentation before symptom onset. |
| `G01C` | `pres_consultdate`, `pres_date` | Flags admission/presentation before the first clinical consultation. |
| `G02` | `demog_birthdate`, `pres_date` | Flags date of birth after admission/presentation. |
| `G03` | `readm_prev_date`, `pres_date` | Flags previous-facility presentation after the current admission. |
| `G04` | `crito_icu_date`, `crito_icu_disdate` | Flags first ICU discharge before first ICU admission. |
| `G05` | `medi_medstartdate`, `medi_medenddate` | Flags medication stop date before medication start date; checked per medication row. |
| `G06` | `pres_date`, `follow_date` | Flags follow-up date before admission/presentation; checked per follow-up row. |
| `G07` | `follow_outcome_date`, `follow_date` | Flags outcome date after the follow-up assessment date; checked per follow-up row. |
| `G16` | `pres_date`, `outco_date` | Flags outcome date before admission/presentation. |
| `G17` | `pres_date`, `daily_date` | Flags daily assessment date before admission/presentation; checked per daily row. |
| `G19` | `daily_date`, `outco_date` | Flags daily assessment date after outcome date; checked per daily row. |
| `G18` | `demog_birthknow`, `demog_birthdate`, `pres_date`, `demog_calcage_days` | When date of birth is recorded as known, compares calculated age in days with the interval from date of birth to admission. Flags a difference greater than one day. |

### Clinical plausibility and other consistency checks

| Rule | Variables required | Check |
|---|---|---|
| `G08` | `vital_systolicbp`, `vital_diastolicbp` | Flags systolic blood pressure less than or equal to diastolic pressure; checked per vital-sign row. |
| `G09` | `crito_icu_date`, `crito_icu_disdate`, `crito_icu_dur` | Compares first ICU duration with the admission and discharge dates. Flags a difference greater than one day; checked at participant level. |
| `G10` | `medi_medongoing`, `medi_medenddate` | Flags medication marked ongoing (`1`) when a stop date is present; checked per medication row. |
| `G11` | `crito_icu_ongoing`, `crito_icu_disdate` | Flags ICU marked ongoing (`1`) when an ICU discharge date is present. |
| `G12` | `outco_outcome`, `inter_suppleo2_ongoing`, `inter_nivent_ongoing`, `inter_invent_ongoing`, `crito_icu_ongoing` | For outcome codes `1`, `4`, or `6`, flags if any listed intervention or ICU admission is still marked ongoing (`1`). |
| `G14-inclu_testreason` | `inclu_testreason`, `inclu_testreason_otth` | If the reason is coded `88` (“Other”), flags a blank detail field. |
| `G14-pres_adm_reas` | `pres_adm_reas`, `pres_adm_reasoth` | If the admission reason is coded `88` (“Other”), flags a blank detail field. |
| `G14-readm_prev_reastrans` | `readm_prev_reastrans`, `readm_prev_reastrans_oth` | If the previous-facility transfer reason is coded `88` (“Other”), flags a blank detail field. |
| `G14-demog_sex` | `demog_sex`, `demog_sex_oth` | If sex is coded `88` (“Other”), flags a blank detail field. |
| `G14-demog_gender` | `demog_gender`, `demog_gender_oth` | If gender is coded `88` (“Other”), flags a blank detail field. |
| `G15` | `subjid` | Flags a participant ID used on more than one REDCap record within the same DAG. |

There is currently **no oxygen/saturation-context rule** in the catalog. The former `G13` check was removed because room-air and oxygen-supported saturation values may both be valid measurements collected for comparison.

Rules are initial data-quality checks for review with the study team. Date and clinical queries should be verified by a site or clinician; they are not automatic corrections or diagnoses. Participant-level checks search across exported events, while row-scoped checks retain event and repeating-instance context in the report.

## Add more rules

Open `redcap_arc_data_quality.py` and find the `ADD NEW RULES HERE` section inside `_build_rules()`. Add a checker function and register it in the `rules` list with:

1. A unique rule ID and quality dimension.
2. The ARC variable names required by that rule.
3. `scope="participant"` for a participant-level comparison or `scope="row"` for event/repeat-specific checks.
4. A plain-language query created with `_query(rule, context, field, value, message)`.

The runner automatically skips a rule unless every listed field appears in the selected data dictionary. A skipped rule is written to `skipped_rules.csv`; it does not stop the run.

## DAG handling

The API export requests DAG labels and creates a separate query CSV for each returned DAG. A record without a DAG assignment is grouped under `No_DAG`. Output filenames sanitize DAG labels, while the report contents retain the original DAG name only in the summary. Check the REDCap API user's DAG permissions and export settings before distributing reports.

## Review before sending queries

This is a starting implementation. Confirm each rule's clinical interpretation, thresholds, and query wording with the study PI/clinical team before operational use. The script creates CSV reports; it does not create or send REDCap Data Quality queries and does not email sites.
