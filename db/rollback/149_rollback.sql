-- Undo 149. Which banks each client left out is lost, and those banks see the requests again: first switch the choice off in
-- the app admin site and close the open requests that have one. Then bring the API back to the version before it.
DO $do$
DECLARE e record; d text;
BEGIN
  IF EXISTS (SELECT 1 FROM integration.request_shadow s JOIN marketplace.request r ON r.id = s.request_id
              WHERE s.excluded_institutions <> '{}' AND r.status IN ('open', 'bidding')) THEN
    RAISE EXCEPTION '149 rollback: an open request is kept from a bank. It would see it.'; END IF;
  FOR e IN SELECT * FROM (VALUES
    ('marketplace.decline_request(uuid,uuid,uuid,text)', '  IF NOT FOUND THEN RAISE EXCEPTION ''DECLINE_NOT_FOUND''; END IF;', '  IF NOT FOUND OR integration.kept_from(p_institution_id, p_request_id) THEN RAISE EXCEPTION ''DECLINE_NOT_FOUND''; END IF;'),
    ('institution.apply_section_policy(governance.action)', '(x.test_for IS NULL OR x.test_for = a.institution_id)', '(x.test_for IS NULL OR x.test_for = a.institution_id) AND NOT integration.kept_from(a.institution_id, x.id)'),
    ('institution.run_sections()', '(x.test_for IS NULL OR x.test_for = b.id)', '(x.test_for IS NULL OR x.test_for = b.id) AND NOT integration.kept_from(b.id, x.id)'),
    ('institution.section_banks_for(uuid)', '(r.test_for IS NULL OR r.test_for = p.institution_id)', '(r.test_for IS NULL OR r.test_for = p.institution_id) AND NOT integration.kept_from(p.institution_id, r.id)'),
    ('institution.member_sees_request(uuid,uuid)', '  IF NOT FOUND THEN RETURN false; END IF;
  pol :=', '  IF NOT FOUND OR integration.kept_from(m.institution_id, p_request) THEN RETURN false; END IF;
  pol :='),
    ('marketplace.bid_market_problem(uuid,uuid)', '(rq.test_for is null or rq.test_for = p_institution)', '(rq.test_for is null or rq.test_for = p_institution) and not integration.kept_from(p_institution, rq.id)'),
    ('integration.apply_request_published(jsonb)', 'joint = EXCLUDED.joint,', 'joint = EXCLUDED.joint, excluded_institutions = EXCLUDED.excluded_institutions,'),
    ('integration.apply_request_published(jsonb)', 'd -> ''co_applicants'', d -> ''joint'')', 'd -> ''co_applicants'', d -> ''joint'', integration.excluded_in((d ->> ''request_id'')::uuid, d))'),
    ('integration.apply_request_published(jsonb)', 'country, co_applicants, joint)', 'country, co_applicants, joint, excluded_institutions)')) v(fn, was, now) LOOP
    d := pg_get_functiondef(e.fn::regprocedure);
    IF (length(d) - length(replace(d, e.now, ''))) / length(e.now) <> 1 THEN RAISE EXCEPTION '149 rollback: not as expected: %', e.fn; END IF;
    EXECUTE replace(d, e.now, e.was);
  END LOOP;
END $do$;
DROP POLICY client_choice ON marketplace.request;
DROP FUNCTION institution.requests_not_for_us(), integration.publish_institutions(), integration.build_institutions(), integration.kept_from(uuid, uuid), integration.excluded_in(uuid, jsonb);
ALTER TABLE integration.request_shadow DROP COLUMN excluded_institutions;
