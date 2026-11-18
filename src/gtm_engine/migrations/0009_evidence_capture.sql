CREATE TABLE evidence_capture_revisions (
    evidence_id TEXT PRIMARY KEY NOT NULL REFERENCES source_evidence(id) ON DELETE RESTRICT,
    stream_key TEXT NOT NULL,
    revision_number INTEGER NOT NULL CHECK (revision_number >= 1),
    previous_evidence_id TEXT REFERENCES evidence_capture_revisions(evidence_id) ON DELETE RESTRICT,
    content_fingerprint TEXT NOT NULL CHECK (
        length(content_fingerprint) = 64 AND content_fingerprint NOT GLOB '*[^0-9a-f]*'
    ),
    content_json TEXT NOT NULL CHECK (json_valid(content_json) AND json_type(content_json) = 'object'),
    verification_status TEXT NOT NULL CHECK (verification_status IN ('Pending Review', 'Needs Review')),
    verification_reason TEXT NOT NULL CHECK (length(trim(verification_reason)) > 0),
    UNIQUE (stream_key, revision_number),
    UNIQUE (previous_evidence_id),
    CHECK ((revision_number = 1) = (previous_evidence_id IS NULL))
);

CREATE TABLE evidence_capture_observations (
    evidence_id TEXT NOT NULL REFERENCES evidence_capture_revisions(evidence_id) ON DELETE RESTRICT,
    retrieved_at TEXT NOT NULL CHECK (
        retrieved_at GLOB '????-??-??T??:??:??.??????Z' AND julianday(retrieved_at) IS NOT NULL
    ),
    PRIMARY KEY (evidence_id, retrieved_at)
);

CREATE TRIGGER evidence_capture_observation_validate_insert
BEFORE INSERT ON evidence_capture_observations
WHEN NOT EXISTS (
    SELECT 1 FROM evidence_capture_revisions AS revision
    JOIN source_evidence AS citation ON citation.id = revision.evidence_id
    WHERE revision.evidence_id = NEW.evidence_id
      AND NOT EXISTS (
          SELECT 1 FROM evidence_capture_revisions WHERE previous_evidence_id = NEW.evidence_id
      )
      AND NEW.retrieved_at > COALESCE((
          SELECT MAX(retrieved_at) FROM evidence_capture_observations WHERE evidence_id = NEW.evidence_id
      ), citation.date_accessed)
)
BEGIN
    SELECT RAISE(ABORT, 'evidence observations require the current revision and a later retrieval');
END;

CREATE TRIGGER evidence_capture_observation_no_update
BEFORE UPDATE ON evidence_capture_observations
BEGIN
    SELECT RAISE(ABORT, 'evidence capture observations are append-only');
END;

CREATE TRIGGER evidence_capture_observation_no_delete
BEFORE DELETE ON evidence_capture_observations
BEGIN
    SELECT RAISE(ABORT, 'evidence capture observations are append-only');
END;

CREATE TRIGGER evidence_capture_validate_insert
BEFORE INSERT ON evidence_capture_revisions
WHEN EXISTS (
    SELECT 1 FROM evidence_capture_revisions
    WHERE evidence_id = NEW.evidence_id
       OR (stream_key = NEW.stream_key AND revision_number = NEW.revision_number)
       OR previous_evidence_id = NEW.previous_evidence_id
) OR NOT EXISTS (
    SELECT 1 FROM source_evidence AS citation
    WHERE citation.id = NEW.evidence_id
      AND citation.evidence_type = 'offline_source_capture'
      AND citation.contact_id IS NULL
      AND citation.company_id IS json_extract(NEW.content_json, '$.company_id')
      AND citation.project_id IS json_extract(NEW.content_json, '$.project_id')
      AND citation.source_url IS json_extract(NEW.content_json, '$.source_url')
      AND citation.source_title IS json_extract(NEW.content_json, '$.source_title')
      AND citation.published_at IS json_extract(NEW.content_json, '$.published_at')
      AND citation.claim_supported IS json_extract(NEW.content_json, '$.excerpt')
      AND citation.date_accessed GLOB '????-??-??T??:??:??.??????Z'
      AND julianday(citation.date_accessed) IS NOT NULL
      AND (
        NEW.revision_number = 1 OR EXISTS (
          SELECT 1 FROM evidence_capture_revisions AS previous
          JOIN source_evidence AS prior_citation ON prior_citation.id = previous.evidence_id
          WHERE previous.evidence_id = NEW.previous_evidence_id
            AND previous.stream_key = NEW.stream_key
            AND previous.revision_number = NEW.revision_number - 1
            AND prior_citation.company_id = citation.company_id
            AND prior_citation.project_id IS citation.project_id
            AND prior_citation.source_url = citation.source_url
            AND json_extract(previous.content_json, '$.source_identifier')
                IS json_extract(NEW.content_json, '$.source_identifier')
            AND json_extract(previous.content_json, '$.excerpt_locator')
                IS json_extract(NEW.content_json, '$.excerpt_locator')
            AND citation.date_accessed > COALESCE((
                SELECT MAX(retrieved_at) FROM evidence_capture_observations
                WHERE evidence_id = previous.evidence_id
            ), prior_citation.date_accessed)
            AND previous.content_fingerprint <> NEW.content_fingerprint
        )
      )
)
BEGIN
    SELECT RAISE(ABORT, 'evidence capture scope or revision does not match');
END;

CREATE TRIGGER evidence_capture_no_update
BEFORE UPDATE ON evidence_capture_revisions
BEGIN
    SELECT RAISE(ABORT, 'evidence capture revisions are append-only');
END;

CREATE TRIGGER evidence_capture_no_delete
BEFORE DELETE ON evidence_capture_revisions
BEGIN
    SELECT RAISE(ABORT, 'evidence capture revisions are append-only');
END;

CREATE TRIGGER evidence_capture_citation_no_update
BEFORE UPDATE ON source_evidence
WHEN EXISTS (SELECT 1 FROM evidence_capture_revisions WHERE evidence_id = OLD.id)
BEGIN
    SELECT RAISE(ABORT, 'capture citations are immutable');
END;

CREATE TRIGGER evidence_capture_citation_no_replace
BEFORE INSERT ON source_evidence
WHEN EXISTS (SELECT 1 FROM evidence_capture_revisions WHERE evidence_id = NEW.id)
BEGIN
    SELECT RAISE(ABORT, 'capture citations are immutable');
END;
