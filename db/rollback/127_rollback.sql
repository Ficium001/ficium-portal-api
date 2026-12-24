-- Undo 127. The API from before it writes the call log without the new column.

DROP FUNCTION institution.set_api_alert(boolean, integer);
DROP TABLE institution.api_alert;
DROP TRIGGER counted ON institution.api_call;
DROP FUNCTION institution.count_api_calls();
DROP TABLE institution.api_usage;
ALTER TABLE institution.api_call DROP COLUMN operation;
DROP INDEX institution.api_call_path_idx;
CREATE INDEX webhook_delivery_institution_id_fk_idx ON institution.webhook_delivery (institution_id);
DROP INDEX institution.webhook_delivery_institution_idx;
