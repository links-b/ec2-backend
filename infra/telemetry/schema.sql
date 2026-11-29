-- Run once through psql with autocommit and ON_ERROR_STOP. Aurora DSQL allows
-- one DDL operation per transaction. The writer uses only these two routines.
CREATE ROLE telemetry_writer WITH LOGIN;
CREATE SCHEMA telemetry;
REVOKE ALL ON SCHEMA telemetry FROM PUBLIC;
GRANT USAGE ON SCHEMA telemetry TO telemetry_writer;

CREATE TABLE telemetry.daily_counts (
    observed_date date NOT NULL,
    dimension text NOT NULL,
    cell_row smallint NOT NULL CHECK (cell_row BETWEEN 0 AND 149),
    cell_col smallint NOT NULL CHECK (cell_col BETWEEN 0 AND 149),
    client_family text NOT NULL CHECK (client_family IN ('ios', 'android', 'web', 'cli', 'other')),
    profile text NOT NULL,
    observations bigint NOT NULL CHECK (observations > 0),
    PRIMARY KEY (observed_date, dimension, cell_row, cell_col, client_family, profile),
    CHECK ((dimension = 'location' AND profile = 'none') OR
           (dimension IN ('route_origin', 'route_destination') AND profile IN ('walking', 'shade', 'shade_wind')))
);

CREATE FUNCTION telemetry.increment(p_day date, p_dimension text, p_row smallint, p_col smallint,
                                    p_family text, p_profile text, p_increment integer)
RETURNS void LANGUAGE sql SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
BEGIN ATOMIC
    INSERT INTO telemetry.daily_counts
        (observed_date, dimension, cell_row, cell_col, client_family, profile, observations)
    SELECT p_day, p_dimension, p_row, p_col, p_family, p_profile, p_increment
    WHERE p_increment BETWEEN 1 AND 64
      AND p_day BETWEEN (statement_timestamp() AT TIME ZONE 'Asia/Tokyo')::date - 1
                    AND (statement_timestamp() AT TIME ZONE 'Asia/Tokyo')::date
    ON CONFLICT (observed_date, dimension, cell_row, cell_col, client_family, profile)
    DO UPDATE SET observations = telemetry.daily_counts.observations + EXCLUDED.observations;
END;

CREATE FUNCTION telemetry.prune()
RETURNS SETOF integer LANGUAGE sql SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
BEGIN ATOMIC
    DELETE FROM telemetry.daily_counts AS retained
    USING (
        SELECT observed_date, dimension, cell_row, cell_col, client_family, profile
        FROM telemetry.daily_counts
        WHERE observed_date < (statement_timestamp() AT TIME ZONE 'Asia/Tokyo')::date - 29
        ORDER BY observed_date, dimension, cell_row, cell_col, client_family, profile
        LIMIT 512
    ) AS expired
    WHERE (retained.observed_date, retained.dimension, retained.cell_row, retained.cell_col,
           retained.client_family, retained.profile) =
          (expired.observed_date, expired.dimension, expired.cell_row, expired.cell_col,
           expired.client_family, expired.profile)
    RETURNING 1;
END;

REVOKE ALL ON FUNCTION telemetry.increment(date, text, smallint, smallint, text, text, integer) FROM PUBLIC;
REVOKE ALL ON FUNCTION telemetry.prune() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION telemetry.increment(date, text, smallint, smallint, text, text, integer) TO telemetry_writer;
GRANT EXECUTE ON FUNCTION telemetry.prune() TO telemetry_writer;
AWS IAM GRANT telemetry_writer TO :'writer_role_arn';
