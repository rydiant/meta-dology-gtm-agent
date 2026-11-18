# HubSpot Import Mapping

This is a proposed manual mapping for the local CSV export. No HubSpot account or property schema was queried, no custom properties were created, and no records were imported. HubSpot property labels and account configuration can vary; confirm the property and option values in the destination portal before any import.

## Standard properties

| Export file / column | HubSpot object and standard property label | Import guidance |
|---|---|---|
| `qualified_companies.csv: company_name` | Company — Company name | Standard property; HubSpot accepts Company name or Company domain name to create companies. |
| `qualified_companies.csv: company_domain` | Company — Company domain name | Standard unique identifier for matching existing company records. HubSpot's current import guidance says this field accepts the top-level domain; do not collapse a subdomain to its parent automatically because that can conflate distinct legal entities. Review such values manually or omit them from association imports. |
| `qualified_companies.csv: company_website` | Company — Website URL | Standard property. HubSpot says populating Website URL also fills Company domain name. Preserve the source website value; do not guess it from another field. |
| `qualified_companies.csv: company_location` | No direct single standard equivalent | The stored location is an undivided value, so do not split it into City, State/Region, or Country/Region by guess. Use a proposed custom property below or leave standard location fields blank until reviewed. |
| `verified_contacts.csv: first_name` | Contact — First name | Standard property. |
| `verified_contacts.csv: last_name` | Contact — Last name | Standard property. |
| `verified_contacts.csv: job_title` | Contact — Job title | Standard property. |
| `verified_contacts.csv: work_email` | Contact — Email | Standard primary email property. This column is populated only by a currently eligible, approved contact export. |
| `verified_contacts.csv: linkedin_url` | Contact — LinkedIn URL | Standard property label where available; confirm the property is present in the portal before mapping. |
| `verified_contacts.csv: company_domain` | Company association identifier — Company domain name | This is an association key for a multi-object import, not a contact property. Use the company domain or the destination HubSpot Company Record ID as the association identifier. Do not associate contacts by company name alone. |

The source columns `qualification_status`, `qualification_decided_at_utc`, `qualification_rules_version`, project facts, evidence URLs, QA issue fields, and audit references are not default properties for this export. Do not map review or evidence/audit CSV fields into ordinary CRM properties.

## Proposed custom properties

The labels and suggested internal names below are proposals only. They do not currently exist by virtue of this document. Create and validate them in the destination HubSpot portal only after the relevant human approval workflow is implemented.

| Object | Proposed label | Suggested internal name | Suggested type / use |
|---|---|---|---|
| Company | Meta-dology ICP qualification status | `metadology_icp_qualification_status` | Dropdown: Qualified, Disqualified, Needs Review. Only import after authorized final decisions exist. |
| Company | Meta-dology qualification decision date | `metadology_qualification_decision_date` | Date/time; maps from `qualification_decided_at_utc`. |
| Company | Meta-dology qualification rules version | `metadology_qualification_rules_version` | Single-line text; maps from `qualification_rules_version`. |
| Company | Meta-dology verified business location | `metadology_verified_business_location` | Single-line text; preserves the source's combined `company_location` without guessing city/state splits. |
| Company | Meta-dology qualifying project summary | `metadology_qualifying_project_summary` | Single-line or multi-line text; optionally assembled by a human from the selected project fields. Do not map multiple project facts into one project claim. |
| Company | Meta-dology qualifying project value USD | `metadology_qualifying_project_value_usd` | Number/currency; only map documented value from an approved export. |
| Contact | Meta-dology email verification status | `metadology_email_verification_status` | Dropdown; for the approved contact export, value is Valid. A provider Valid result alone is insufficient. |
| Contact | Meta-dology email verification date | `metadology_email_verification_date` | Date/time; maps from `email_verified_at_utc` after reviewing the associated approval. |

Avoid copying evidence URLs, reviewer identities, QA fingerprints, enrichment inputs, or provider payloads into general CRM fields. If a future audited use case needs source citations in HubSpot, create a separately reviewed custom field with an explicit retention and access policy.

## Association and import procedure

For existing companies, match with Company domain name or the HubSpot Company Record ID. For contacts, use Email or the HubSpot Contact Record ID as the contact identifier and include Company domain name or Company Record ID as the associated company identifier in the multi-object import. HubSpot's import documentation warns that associations without unique identifiers can create duplicates; the company domain property also may not accept subdomains for this association flow. Check exact property mapping and the preview before confirming an import.

Recommended manual sequence, only after separate import authorization:

1. Import or update companies using Company domain name or Record ID; inspect duplicate and association preview.
2. Import contacts only from `verified_contacts.csv`, using Email or Contact Record ID and an explicit Company domain/Record ID association.
3. Map only standard and custom fields approved for the specific workflow. Do not import `needs_review.csv` or `enrichment_attempts.csv` into normal company/contact properties.
4. Review HubSpot's import errors and associations manually. This repository does not perform the import.

## Sources

- [HubSpot default company properties](https://knowledge.hubspot.com/properties/hubspot-crm-default-company-properties)
- [HubSpot default contact properties](https://knowledge.hubspot.com/properties/hubspots-default-contact-properties)
- [HubSpot import file format and unique identifiers](https://knowledge.hubspot.com/import-and-export/set-up-your-import-file)
- [HubSpot import tool and record associations](https://knowledge.hubspot.com/import-and-export/understand-the-import-tool)
