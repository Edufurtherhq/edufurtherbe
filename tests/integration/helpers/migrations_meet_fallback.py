"""What `test_migrations_meet_fallback.py` shares with other test modules."""

#: One confirmed Daily session with both rows, built in SQL: the factories need head.
SEED = """
INSERT INTO users (id, auth_id, email, primary_role, timezone) VALUES
  ('00000000-0000-7000-8000-000000000001', gen_random_uuid(), 'mentor@example.test',
   'mentor', 'Africa/Lagos'),
  ('00000000-0000-7000-8000-000000000002', gen_random_uuid(), 'mentee@example.test',
   'mentee', 'Africa/Lagos');
INSERT INTO sessions (id, mentor_id, mentee_id, status, starts_at, duration_minutes,
                      meeting_provider, external_room_id)
VALUES ('00000000-0000-7000-8000-0000000000a1', '00000000-0000-7000-8000-000000000001',
        '00000000-0000-7000-8000-000000000002', 'confirmed', now(), 30, 'daily', 'ef-daily-x');
INSERT INTO session_participants (session_id, user_id, role) VALUES
  ('00000000-0000-7000-8000-0000000000a1', '00000000-0000-7000-8000-000000000001', 'mentor'),
  ('00000000-0000-7000-8000-0000000000a1', '00000000-0000-7000-8000-000000000002', 'mentee');
"""
