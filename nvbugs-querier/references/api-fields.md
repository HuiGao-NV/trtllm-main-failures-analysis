# NVBugs API Field Reference

## Search Filter Syntax

Search uses `POST /Search/GetBugs` with a JSON array of filters:
```json
[
  {"FieldName": "ModuleName", "FieldValue": "TensorRT - TRT_LLM"},
  {"FieldName": "BugAction", "FieldValue": "NOT *closed*"}
]
```

### Operators in FieldValue

| Operator | Example | Meaning |
|----------|---------|---------|
| `*text*` | `*Open*` | Wildcard match |
| `OR` | `val1 OR val2` | Match either |
| `AND` | `kw1 AND kw2` | Match both |
| `NOT` | `NOT *closed*` | Exclude matches |
| Literal | `Dev - Open - To fix` | Exact match |

### Searchable FieldNames

| FieldName | Description | Example Values |
|-----------|-------------|----------------|
| `Synopsis` | Bug title | `*GPU drop*`, `*[L0]*` |
| `Description` | Bug body text | `*timeout*` |
| `ModuleName` | Module | `TensorRT - TRT_LLM`, `IPP - Blossom Support` |
| `BugAction` | Status | `Dev - Open - To fix`, `* Open *`, `NOT *closed*` |
| `BugSeverity` | Severity | `1-System Crash`, `3-Functionality`, `5-Performance` |
| `BugPriority` | Priority | `P0-Must have`, `*Showstopper*`, `Unprioritized` |
| `CustomKeyword` | Keywords | `Committed TensorRT LLM v0.17`, `blossom_cust_trt` |
| `Disposition` | Disposition | `Open issue`, `RFE - Implemented` |
| `BugRequesterFullName` | Requester (full name) | `Abby Wei` |
| `BugEngineerFullName` | Assigned engineer (full name) | `Abby Wei` |
| `ActionReqByFullName` | ARB / Action Required By (full name) | `Abby Wei` |

## Common Modules

| Module Name | Key | Used For |
|-------------|-----|----------|
| `TensorRT - TRT_LLM` | 19647 | TRT-LLM bugs |
| `TensorRT - Infrastructure` | 5035 | TRT infra bugs |
| `TensorRT - Tests_tools` | — | TRT test/tool bugs |
| `TensorRT - Operators` | — | TRT operator bugs |
| `IPP - Blossom Support` | 22291 | Blossom CI infra |

## BugAction (Status) Values

| Value | Key | Meaning |
|-------|-----|---------|
| `Dev - Open - To fix` | 34 | Open, assigned to fix |
| `Dev - Open - Blocked` | — | Blocked on dependency (**NOT settable via API**, must use NVBugs web UI) |
| `Dev - Open - Verify to Close` | 280 | Fix done, needs verification |
| `QA - Open - Verify to close` | — | QA verification pending (**NOT settable via API**, must use NVBugs web UI) |
| `Dev - Closed - Verified` | 279 | Closed |
| `QA - Closed - Verified` | 39 | QA closed |

## Priority Values

| Value | Key |
|-------|-----|
| `*Showstopper*` | — |
| `P0-Must have` | 310 |
| `P1-Should have` | 311 |
| `P2-Nice to have` | 312 |
| `Unprioritized` | 313 |

## GetBug Response Key Fields

| Field | Type | Description |
|-------|------|-------------|
| `BugId` | int | Bug ID |
| `Synopsis` | string | Title |
| `BugAction` | `{Key, Value}` | Status |
| `Priority` | `{Key, Value}` | Priority level |
| `ModuleInfo` | `{Key, Value}` | Module |
| `Disposition` | `{Key, Value}` | Disposition |
| `Description` | string | HTML description |
| `DescriptionPlainTextReadOnly` | string | Plain text description |
| `CustomKeywords` | string | Space-separated keywords |
| `DaysOpen` | int | Days since creation |
| `Regression` | string | Regression status |
| `ARB` | list of `{Key, Value}` | ARB reviewers |
| `RequestDate` | string | Creation date |
| `FixedDate` | string | Fix date |
| `Comments` | list | Bug comments |
| `Origin` | string | Bug origin |
