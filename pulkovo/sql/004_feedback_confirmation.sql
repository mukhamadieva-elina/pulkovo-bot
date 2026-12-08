ALTER TABLE feedback_surveys ADD COLUMN confirmation_prompt BIGINT NOT NULL DEFAULT 0
    CHECK(confirmation_prompt IN (0,1));
ALTER TABLE feedback_surveys ADD COLUMN helpfulness TEXT
    CHECK(helpfulness IN ('yes','no','more'));
ALTER TABLE feedback_surveys ADD COLUMN helpfulness_at DOUBLE PRECISION;
