-- A durable high-water mark prevents replay of history after bot restarts.
CREATE TABLE vk_incoming_checkpoints (
 peer_id BIGINT PRIMARY KEY,
 last_cmid BIGINT NOT NULL DEFAULT 0,
 checked_at DOUBLE PRECISION NOT NULL
);
