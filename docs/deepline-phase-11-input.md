# Deepline discovery input for Phase 11

Deepline's free company search can populate the existing private Phase 11 input without a seed company or a manually prepared CSV. The local adapter consumes a completed search response. Phase 11 then applies the existing ICP evaluators. Company search rows are identity hints. Confirm geography, entity type, development relationship, project, current stage, and documented USD cost using supporting sources before treating a candidate as provisionally qualified.

## Repeat the free discovery

Use Deepline catalog search and describe to confirm that `free_simple_company_search` is currently free and read-only in the selected workspace. Execute it with a single read-only `sql` input and without spend confirmation. The first run used this query.

```sql
SELECT company_name, domain, industry, location, employee_count, linkedin_url
FROM companies
WHERE (industry ILIKE 'Real Estate%' OR industry ILIKE 'Commercial Real Estate%')
  AND location ILIKE '%United States%'
  AND (company_name ILIKE '% Development%' OR company_name ILIKE '% Developers%')
  AND domain IS NOT NULL AND company_name IS NOT NULL
QUALIFY ROW_NUMBER() OVER (PARTITION BY LOWER(domain) ORDER BY company_name) = 1
ORDER BY CASE WHEN employee_count BETWEEN 20 AND 100 THEN 0 ELSE 1 END,
         updated_at DESC NULLS LAST, company_name
LIMIT 10
```

The name filter narrows the search to an easily identifiable subset and can miss developers whose names use other wording. The employee count affects ordering only. Provider location and headcount are unverified.

Save the response privately as `deepline-discovery.json` in a fresh approved directory, such as a new folder under the ignored `private_leads` directory. Use an object with `tool_id`, `captured_at_utc` set to the actual UTC capture time, and `receipt` set to the structured tool response. The adapter reads the completed job ID and the complete `toolResponse.rawV2` table. The capture preserves discovery tool ID, job ID, provider fields, and billing as returned. The Phase 11 research timestamp records the discovery capture time for these discovery-only rows. Refresh it when documenting actual project research.

From the repository root in PowerShell, set the path to the private directory you selected.

```powershell
$env:PYTHONPATH = Join-Path (Get-Location) 'src'
$python = "$env:LOCALAPPDATA\Programs\Python\Python313\python.exe"
$pilot = 'C:\path\to\approved-private-run-directory'
& $python -m gtm_engine.deepline_pilot_input --private-dir $pilot --input deepline-discovery.json
& $python -m gtm_engine.manual_pilot --private-dir $pilot assess --input deepline-research.csv
```

The first command creates `deepline-research.csv` with the exact Phase 11 headers and refuses to replace an existing input. The second writes `review.csv` with assessment reasons and missing research. See the [Phase 11 runbook](phase-11-manual-pilot.md) for review decisions and corrections.

## First live batch and remaining boundary

The free search returned 10 unique company records and charged zero credits. Phase 11 assessed all 10 as Needs Review. The search provided no project evidence URLs, development costs, or people. The workflow has an automated discovery handoff and a manual evidence review boundary.

All 527 offline tests passed, including four adapter tests. The protected pilot database matched its recorded SHA-256.

Project evidence retrieval still needs an approved source route. Keep the catalog price and actual billing distinct. For example, the Deepline catalog quoted `brave_web_search` at 0.1 credit per call. One query per candidate across 10 candidates is 1 credit ($0.10) at that rate, with no retries or page retrieval. Search results are leads to supporting sources. Project evidence still needs source inspection. Paid execution requires both run-specific approval and a code-level spending control. Production Contact Discovery and email gates remain separate.
