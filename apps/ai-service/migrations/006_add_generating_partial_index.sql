-- GENERATING 메시지 부분 인덱스 — 정리용 UPDATE 의 전체 스캔 제거
--
-- ai-service 는 5분마다 cleanup_stuck_generating_messages 로
--   UPDATE chat_messages SET status = 'ERROR', ...
--   WHERE status = 'GENERATING' AND question_created_at < <cutoff_ms>
-- 를 실행한다(app/services/supabase_db.py). status 에 인덱스가 없어 대상이 0건이어도
-- 매번 chat_messages 전체를 Seq Scan 했다.
--
-- GENERATING 행만 담는 부분 인덱스라 평소 크기는 8KB 수준이고 쓰기 부담이 거의 없다.
--
-- 주의: 조건식이 정확히 status = 'GENERATING' 일 때만 쓰인다. 필터 값이 파라미터로
--       전달되고 플래너가 generic plan 을 고르면 부분 인덱스를 쓰지 못한다.
--       적용 후 pg_stat_user_indexes.idx_scan 이 늘고 pg_stat_user_tables.seq_scan 이
--       멈추는지 확인한다.
-- 주의: CONCURRENTLY 를 쓰지 않는다. 테이블 본문이 작아(2026-12 기준 14MB) 금방 끝나고,
--       SQL Editor 등 트랜잭션으로 감싸 실행하는 경로에서는 CONCURRENTLY 가 실패한다.
--       생성 동안 chat_messages 쓰기가 잠깐 대기한다.
--
-- 롤백: DROP INDEX IF EXISTS idx_messages_generating;

CREATE INDEX IF NOT EXISTS idx_messages_generating
  ON chat_messages (question_created_at)
  WHERE status = 'GENERATING';
