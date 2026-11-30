CREATE OR REPLACE PROCEDURE AW.FLOW_ANALYSIS.SP_RUN_FAST_SCAN_V3("P_CONFIG_ID" NUMBER(38,0), "P_START_DATE" DATE DEFAULT null, "P_END_DATE" DATE DEFAULT null, "P_INCLUDE_CURTAILMENT" BOOLEAN DEFAULT TRUE, "P_ISO_MARKET_ID" NUMBER(38,0) DEFAULT 6, "P_MODE" VARCHAR DEFAULT 'NEW_ONLY', "P_SNAPSHOT_TABLE" VARCHAR DEFAULT null)
RETURNS VARIANT
LANGUAGE SQL
EXECUTE AS OWNER
AS '
DECLARE
    v_psenshiftid INT;
    v_from_num INT;
    v_to_num INT;
    v_ckt VARCHAR(10);
    v_ctg_label VARCHAR(100);
    v_direction INT;
    v_ptoid INT;
    v_branch_label VARCHAR(200);
    v_branch_name VARCHAR(400);
    v_default_rate_b FLOAT;
    v_default_rate_b_rt FLOAT;
    v_cim_file_id INT := 205;
    v_actual_start DATE;
    v_actual_end DATE;
    v_rows_inserted INT;
    v_start_time TIMESTAMP_NTZ := CURRENT_TIMESTAMP();
    v_wh_name VARCHAR := CURRENT_WAREHOUSE();
    v_elapsed_ms INT;
    v_existing_row_count INT;
    v_mode VARCHAR;
    v_status VARCHAR;
    -- Working tables are session-scoped and the orchestrator runs 18 children in ONE session (2026-09-30: 20 children
    -- died on ''TMP_INJECTION_FLOW does not exist'' while a sibling replaced it, and the survivors could read a sibling''s
    -- table). Every name carries the config id; dropped in step 10 and in the exception handler.
    v_t_shifts VARCHAR;
    v_t_flow VARCHAR;
    v_t_bind VARCHAR;
    v_t_snap VARCHAR;
    v_own_snap BOOLEAN DEFAULT FALSE;
BEGIN
    v_t_shifts := ''TMP_STATION_KV_SHIFTS_'' || :P_CONFIG_ID;
    v_t_flow   := ''TMP_INJECTION_FLOW_''    || :P_CONFIG_ID;
    v_t_bind   := ''TMP_BINDING_ROWS_''      || :P_CONFIG_ID;

    -- 0. Mode gate (2026-09-30). Closed vocabulary; anything else is a FAILED run, not a guess.
    --    NEW_ONLY : the manual re-run contract, unchanged - a config that already has rows is skipped.
    --    APPEND   : the daily refresh - fall through to step 2, which resumes from the last scanned day.
    --    REPLACE  : wipe this config''s rows in both result tables, then scan as if it were new.
    v_mode := UPPER(COALESCE(:P_MODE, ''NEW_ONLY''));
    IF (v_mode NOT IN (''NEW_ONLY'', ''APPEND'', ''REPLACE'')) THEN
        INSERT INTO FLOW_ANALYSIS.FAST_SCAN_RUN_LOG (CONFIG_ID, ROWS_INSERTED, STATUS, ERROR_MESSAGE)
        VALUES (:P_CONFIG_ID, 0, ''FAILED'', ''P_MODE must be NEW_ONLY, APPEND or REPLACE, got '' || COALESCE(:P_MODE, ''<null>''));
        RETURN OBJECT_CONSTRUCT(''status'', ''FAILED'', ''error'', ''P_MODE must be NEW_ONLY, APPEND or REPLACE'', ''mode'', :P_MODE);
    END IF;
    SELECT COUNT(*) INTO v_existing_row_count FROM FLOW_ANALYSIS.FAST_SCAN_RESULTS WHERE CONFIG_ID = :P_CONFIG_ID;
    IF (v_mode = ''NEW_ONLY'' AND v_existing_row_count > 0) THEN
        INSERT INTO FLOW_ANALYSIS.FAST_SCAN_RUN_LOG (CONFIG_ID, START_DATE, END_DATE, ROWS_INSERTED, STATUS)
        VALUES (:P_CONFIG_ID, :v_actual_start, :v_actual_end, 0, ''EXISTING_CONFIG_ID'');
        RETURN OBJECT_CONSTRUCT(''status'', ''EXISTING_CONFIG_ID'', ''rows'', 0);
    END IF;
    IF (v_mode = ''REPLACE'' AND v_existing_row_count > 0) THEN
        -- both tables, or step 8''s windowed delete would leave RT rows for hours the new scan never reaches
        DELETE FROM FLOW_ANALYSIS.FAST_SCAN_RT_CONSTRAINTS WHERE CONFIG_ID = :P_CONFIG_ID;
        DELETE FROM FLOW_ANALYSIS.FAST_SCAN_RESULTS        WHERE CONFIG_ID = :P_CONFIG_ID;
    END IF;

    -- 1. Get config parameters (now includes BRANCH_NAME)
    SELECT PSENSHIFTID, FROM_NUM, TO_NUM, CKT, CTG_LABEL, DIRECTION, PTOID,
           BRANCH_LABEL, DEFAULT_RATE_B, DEFAULT_RATE_B_RT, BRANCH_NAME
    INTO :v_psenshiftid, :v_from_num, :v_to_num, :v_ckt, :v_ctg_label,
         :v_direction, :v_ptoid, :v_branch_label, :v_default_rate_b, :v_default_rate_b_rt, :v_branch_name
    FROM FLOW_ANALYSIS.FAST_SCAN_CONFIG
    WHERE CONFIG_ID = :P_CONFIG_ID;

    -- 2. Determine date range. With no start date, resume ON the last scanned day (not the day after,
    --    2026-09-30): a scan that ran mid-day left that day half done, and step 7''s NOT EXISTS keeps the
    --    hours already present while step 8 refreshes the day''s RT rows. After a REPLACE the table is
    --    empty for this config and the scan starts from 2022-01-01 as for a new config.
    IF (P_START_DATE IS NULL) THEN
        SELECT COALESCE(DATE_TRUNC(''DAY'', MAX(TIMESTAMP)), ''2022-01-01'')
        INTO v_actual_start
        FROM FLOW_ANALYSIS.FAST_SCAN_RESULTS
        WHERE CONFIG_ID = :P_CONFIG_ID;
    ELSE
        v_actual_start := :P_START_DATE;
    END IF;
    IF (P_END_DATE IS NULL) THEN
        v_actual_end := DATEADD(''year'', 2, v_actual_start);
    ELSE
        v_actual_end := :P_END_DATE;
    END IF;

    -- 3. Skip if no new data needed
    IF (v_actual_start > v_actual_end) THEN
        INSERT INTO FLOW_ANALYSIS.FAST_SCAN_RUN_LOG (CONFIG_ID, START_DATE, END_DATE, ROWS_INSERTED, STATUS)
        VALUES (:P_CONFIG_ID, :v_actual_start, :v_actual_end, 0, ''NO_NEW_DATA'');
        RETURN OBJECT_CONSTRUCT(''status'', ''NO_NEW_DATA'', ''rows'', 0);
    END IF;

    -- 4. Stage 1: bus -> (station, kV) -> station/kV shift factors for this config''s one
    -- fixed shift. CIM 205 for the current model, plus every monthly ERCOT data dictionary
    -- so stations/levels retired before model 205 still map (SE history goes back to 2022).
    CREATE OR REPLACE TEMPORARY TABLE IDENTIFIER(:v_t_shifts) AS
    WITH
    StationBusMapping AS (
        SELECT sv.NAME_SUBSTATION AS StationCode, cn.PSSEBUSNUMBER AS BusNum, TRY_TO_DOUBLE(sv.NAME) AS KV
        FROM (
            SELECT CIMSTATIONVOLTAGELEVELID, CIMFILEID, PSSEBUSNUMBER
            FROM AW.DBO.CIMCONNODE
            WHERE CIMFILEID = :v_cim_file_id AND PSSEBUSNUMBER IS NOT NULL
            QUALIFY ROW_NUMBER() OVER (PARTITION BY PSSEBUSNUMBER ORDER BY CIMCONNODEID) = 1
        ) cn
        JOIN AW.DBO.CIMSTATIONVOLTAGELEVEL sv
          ON sv.CIMFILEID = cn.CIMFILEID AND sv.CIMSTATIONVOLTAGELEVELID = cn.CIMSTATIONVOLTAGELEVELID
        WHERE sv.NAME_SUBSTATION IS NOT NULL AND TRY_TO_DOUBLE(sv.NAME) IS NOT NULL
        UNION
        SELECT NMMSSTATIONCODE, SSWGBUSNUMBER, COALESCE(NMMSBASEKV, TRY_TO_DOUBLE(SSWGBASEKV))
        FROM AW.DBO.ERCOTDATADICTIONARY
        WHERE NMMSSTATIONCODE IS NOT NULL AND SSWGBUSNUMBER IS NOT NULL
          AND COALESCE(NMMSBASEKV, TRY_TO_DOUBLE(SSWGBASEKV)) IS NOT NULL
    ),
    -- Shift factor per (station, kV): buses at the same voltage level of a station are averaged.
    -- AVG(PSENS) not -AVG(PSENS): the new table holds net injection, not withdrawal.
    StationShifts AS (
        SELECT m.StationCode, m.KV, AVG(bs.PSENS) AS StationPSENS
        FROM SHIFT_FACTORS.DBO.BUS_SHIFTS bs
        JOIN StationBusMapping m ON bs.BUSNUM = m.BusNum
        WHERE bs.ISOMARKETID = :P_ISO_MARKET_ID AND bs.PSENSHIFTID = :v_psenshiftid
        GROUP BY m.StationCode, m.KV
        HAVING ABS(AVG(bs.PSENS)) > 0.00001
    ),
    -- SE (station, kV) pairs in range, snapped to the nearest CIM kV of that station (within 1.0 kV).
    -- Range padded -30 min to match TMP_INJECTION_FLOW''s shifted snapshot window.
    StationKvShifts AS (
        SELECT si.NMMSSTATIONCODE AS StationCode, si.KVLEVEL, ss.StationPSENS
        FROM (
            SELECT DISTINCT NMMSSTATIONCODE, KVLEVEL
            FROM AW.DBO.ERCOTSTATIONINJECTION
            WHERE "TIMESTAMP" >= DATEADD(''MINUTE'', -30, :v_actual_start::TIMESTAMP_NTZ)
              AND "TIMESTAMP" <  DATEADD(''MINUTE'', -30, DATEADD(''DAY'', 1, :v_actual_end)::TIMESTAMP_NTZ)
        ) si
        JOIN StationShifts ss
          ON ss.StationCode = si.NMMSSTATIONCODE AND ABS(ss.KV - si.KVLEVEL) <= 1.0
        QUALIFY ROW_NUMBER() OVER (PARTITION BY si.NMMSSTATIONCODE, si.KVLEVEL ORDER BY ABS(ss.KV - si.KVLEVEL)) = 1
    )
    SELECT StationCode, KVLEVEL, StationPSENS FROM StationKvShifts;

    -- 5. Stage 2: flow per SE snapshot, no hourly aggregation, keyed by the one SE TIMESTAMP
    -- per nearest-hour bucket (most station rows in the bucket wins, latest on ties -- same
    -- rule as SP_LOAD_ERCOT_STATION_INJECTION''s TMP_SNAPSHOT).
    -- 5a. The snapshot pick (one station-injection timestamp per hour bucket) depends only on the date window, not on
    -- the config. Alone, this is a GROUP BY over all 260M rows of ERCOTSTATIONINJECTION for EVERY config (half of the
    -- 09-30 run''s time). The orchestrator builds it once per run and passes P_SNAPSHOT_TABLE; a standalone call builds
    -- its own. Buckets are hour-aligned and the window is day-aligned, so filtering a wider table to this window gives
    -- exactly the picks the window alone would.
    IF (P_SNAPSHOT_TABLE IS NULL) THEN
        v_t_snap := ''TMP_SNAPSHOTS_'' || :P_CONFIG_ID;
        v_own_snap := TRUE;
        CREATE OR REPLACE TEMPORARY TABLE IDENTIFIER(:v_t_snap) AS
            SELECT "TIMESTAMP", BUCKET FROM (
                SELECT "TIMESTAMP", DATE_TRUNC(''HOUR'', DATEADD(''MINUTE'', 30, "TIMESTAMP")) AS BUCKET, COUNT(*) AS N
                FROM AW.DBO.ERCOTSTATIONINJECTION
                WHERE "TIMESTAMP" >= DATEADD(''MINUTE'', -30, :v_actual_start::TIMESTAMP_NTZ)
                  AND "TIMESTAMP" <  DATEADD(''MINUTE'', -30, DATEADD(''DAY'', 1, :v_actual_end)::TIMESTAMP_NTZ)
                GROUP BY 1, 2
            )
            QUALIFY ROW_NUMBER() OVER (PARTITION BY BUCKET ORDER BY N DESC, "TIMESTAMP" DESC) = 1;
    ELSE
        v_t_snap := :P_SNAPSHOT_TABLE;
    END IF;

    CREATE OR REPLACE TEMPORARY TABLE IDENTIFIER(:v_t_flow) AS
    WITH
    Snapshots AS (
        SELECT "TIMESTAMP", BUCKET FROM IDENTIFIER(:v_t_snap)
        WHERE "TIMESTAMP" >= DATEADD(''MINUTE'', -30, :v_actual_start::TIMESTAMP_NTZ)
          AND "TIMESTAMP" <  DATEADD(''MINUTE'', -30, DATEADD(''DAY'', 1, :v_actual_end)::TIMESTAMP_NTZ)
    )
    -- HOUR_BUCKET = the hour the snapshot describes (a :57 snapshot describes the top of the
    -- next hour), used downstream to join hourly sources (DAM, PAR).
    SELECT si."TIMESTAMP" AS TIMESTAMP,
           DATE_TRUNC(''HOUR'', DATEADD(''MINUTE'', 30, si."TIMESTAMP")) AS HOUR_BUCKET,
           SUM(ks.StationPSENS * si.NETINJECTIONMW) AS FLOW
    FROM AW.DBO.ERCOTSTATIONINJECTION si
    JOIN Snapshots sn ON sn."TIMESTAMP" = si."TIMESTAMP"
    JOIN IDENTIFIER(:v_t_shifts) ks ON ks.StationCode = si.NMMSSTATIONCODE AND ks.KVLEVEL = si.KVLEVEL
    WHERE si."TIMESTAMP" >= DATEADD(''MINUTE'', -30, :v_actual_start::TIMESTAMP_NTZ)
      AND si."TIMESTAMP" <  DATEADD(''MINUTE'', -30, DATEADD(''DAY'', 1, :v_actual_end)::TIMESTAMP_NTZ)
    GROUP BY si."TIMESTAMP";

    -- 6. Stage 2b: every constraint binding on the branch near each snapshot -- feeds both
    -- this config''s own-contingency RTConstraint pick below and FAST_SCAN_RT_CONSTRAINTS
    -- directly (replaces the CALL to SP_LOAD_FAST_SCAN_RT_CONSTRAINTS, same source scan).
    CREATE OR REPLACE TEMPORARY TABLE IDENTIFIER(:v_t_bind) AS
    WITH
    Snapshots AS (
        SELECT DISTINCT TIMESTAMP FROM IDENTIFIER(:v_t_flow)
    ),
    BranchIds AS (
        SELECT DISTINCT BRANCHID FROM AW.DBO.PTOBRANCH
        WHERE ((FROMNUM = :v_from_num AND TONUM = :v_to_num AND TRIM(CAST(CKT AS VARCHAR)) = TRIM(CAST(:v_ckt AS VARCHAR)))
            OR (FROMNUM = :v_to_num AND TONUM = :v_from_num AND TRIM(CAST(CKT AS VARCHAR)) = TRIM(CAST(:v_ckt AS VARCHAR))))
          AND PTOID = :v_ptoid
    ),
    Binding AS (   -- every binding row for the branch within 30 min of a snapshot
        SELECT s.TIMESTAMP, cfp.DATETIME AS RT_INTERVAL, cdc.CONGCONTNAME AS CONTINGENCY, cdc.ISOCONSTRAINTNAME AS CONSTRAINT_NAME,
               ABS(cfp.CONSTRAINTVALUE) AS RT_VALUE, cfp.CONSTRAINTLIMIT AS RT_LIMIT
        FROM Snapshots s
        JOIN AW.DBO.CONGFQPRICEVIEW cfp
          ON cfp.ISOMARKETID = :P_ISO_MARKET_ID AND cfp.PRICETYPEID = 2
         AND cfp."DATE" BETWEEN DATEADD(''DAY'', -1, :v_actual_start) AND DATEADD(''DAY'', 1, :v_actual_end)
         AND cfp.DATETIME BETWEEN DATEADD(''MINUTE'', -30, s.TIMESTAMP) AND DATEADD(''MINUTE'', 30, s.TIMESTAMP)
        JOIN AW.DBO.CONGDEFCONSTRAINTVIEW cdc ON cdc.CONGCONSTRAINTID = cfp.CONGCONSTRAINTID
        JOIN BranchIds b ON b.BRANCHID = cdc.BRANCHID
    )
    SELECT b.TIMESTAMP, b.RT_INTERVAL, b.CONTINGENCY,
           REPLACE(UPPER(b.CONTINGENCY), '' '', '''') = REPLACE(UPPER(:v_ctg_label), '' '', '''') AS IS_CONFIG_CTG,
           b.CONSTRAINT_NAME, ROUND(b.RT_VALUE, 2) AS RT_CONSTRAINT_VALUE, ROUND(b.RT_LIMIT, 2) AS RT_CONSTRAINT_LIMIT,
           ROUND(b.RT_LIMIT - b.RT_VALUE, 2) AS RT_ACTUAL_HEADROOM,
           b.RT_VALUE AS RT_VALUE_RAW, b.RT_LIMIT AS RT_LIMIT_RAW   -- unrounded, so RTConstraint below can reproduce the main statement''s single-rounding exactly
    FROM Binding b
    -- same tie-break as SP_LOAD_FAST_SCAN_RT_CONSTRAINTS''s Binding QUALIFY: one row per (snapshot, contingency), nearest interval for that contingency
    QUALIFY ROW_NUMBER() OVER (PARTITION BY b.TIMESTAMP, b.CONTINGENCY ORDER BY ABS(TIMESTAMPDIFF(SECOND, b.TIMESTAMP, b.RT_INTERVAL)), b.RT_INTERVAL DESC, b.RT_VALUE DESC) = 1;

    -- 7. Stage 3: THE MAIN CALCULATION, reading TMP_STATION_KV_SHIFTS/TMP_INJECTION_FLOW/TMP_BINDING_ROWS.
    INSERT INTO FLOW_ANALYSIS.FAST_SCAN_RESULTS (
        CONFIG_ID, TIMESTAMP, INJECTION_FLOW,
        DAM_RATE_B, HEADROOM,
        REALTIME_RATE_B, HEADROOM_RT,
        RT_CONSTRAINT_VALUE, RT_CONSTRAINT_LIMIT, RT_ACTUAL_HEADROOM, RT_INTERVAL,
        WIND_IMPACT, SOLAR_IMPACT, HEADROOM_AFTER_CURTAILMENT,
        HEADROOM_DAM_WIND_CURTAILMENT, HEADROOM_DAM_SOLAR_CURTAILMENT, PSENSHIFTID
    )
    WITH
    ParSens AS (
        SELECT
            ps.BUSNUMFROM,
            ps.BUSNUMTO,
            ps.CKT,
            ps.SENSDVALUEDPHASE,
            pes.PARSTATIONID,
            pes.DIRECTION
        FROM SHIFT_FACTORS.DBO.PAR_SHIFTS ps
        INNER JOIN AW.DBO.PARERCOTSTATION pes
            ON ((pes.FROM_BUS_NUM = ps.BUSNUMFROM
                AND pes.TO_BUS_NUM = ps.BUSNUMTO
                AND TRIM(CAST(pes.CKT AS VARCHAR)) = TRIM(CAST(ps.CKT AS VARCHAR)))
            OR (pes.FROM_BUS_NUM = ps.BUSNUMTO
                AND pes.TO_BUS_NUM = ps.BUSNUMFROM
                AND TRIM(CAST(pes.CKT AS VARCHAR)) = TRIM(CAST(ps.CKT AS VARCHAR))))
        WHERE ps.ISOMARKETID = :p_ISO_MARKET_ID and ps.PSENSHIFTID = :v_psenshiftid
    ),
    -- Hourly source: SUM here is across PAR stations at a given hour, not over time.
    ParInjectionFlow AS (
        SELECT DISTINCT
            DATEADD(''HOUR'', pe.HE - 1, pe.DATE) AS HOUR_START,
            SUM(((-30.0 + (pe.FROMTAP - 1.0) * 1.875) * prs.DIRECTION) * prs.SENSDVALUEDPHASE) AS PAR_FLOW
        FROM AW.DBO.PARERCOTVIEW pe
        INNER JOIN ParSens prs ON prs.PARSTATIONID = pe.PARSTATIONID
        WHERE pe.DATE >= :v_actual_start
          AND pe.DATE <= :v_actual_end
        GROUP BY pe.DATE, pe.HE
    ),
    -- Hourly source: exactly one row per branch per HE in ercotDampsseLnView, no aggregate needed.
    DAMLimits AS (
        SELECT DATEADD(''HOUR'', HE - 1, DATE) AS HOUR_START, RATEB AS DAM_RATE_B
        FROM AW.DBO.ercotDampsseLnView
        WHERE DATE >= :v_actual_start AND DATE <= :v_actual_end
          AND branchname = :v_branch_name
    ),
    -- Nearest rating timestamp to the snapshot within +/-30 min; MIN across segments at
    -- that timestamp (the tightest segment is the branch limit).
    RTDynamicRating AS (
        SELECT TIMESTAMP, RT_RATING_TIME, REALTIME_RATE_B FROM (
            SELECT f.TIMESTAMP, r.createTime AS RT_RATING_TIME, MIN(r.EMERGENCYRATINGS) AS REALTIME_RATE_B
            FROM IDENTIFIER(:v_t_flow) f
            JOIN AW.DBO.ERCOTRTDYNAMICRATINGVIEW r
              ON r.branchname = :v_branch_name
             AND r.createTime BETWEEN DATEADD(''MINUTE'', -30, f.TIMESTAMP) AND DATEADD(''MINUTE'', 30, f.TIMESTAMP)
            GROUP BY f.TIMESTAMP, r.createTime
        )
        QUALIFY ROW_NUMBER() OVER (PARTITION BY TIMESTAMP ORDER BY ABS(TIMESTAMPDIFF(SECOND, TIMESTAMP, RT_RATING_TIME)), RT_RATING_TIME DESC) = 1
    ),
    -- Only the config''s own contingency, picked from TMP_BINDING_ROWS (already nearest-interval
    -- deduped per (snapshot, contingency)); re-qualified by time distance in case more than one
    -- raw contingency spelling normalises to the same ctg label at the same snapshot.
    RTConstraint AS (
        SELECT TIMESTAMP, RT_INTERVAL, RT_VALUE_RAW AS RT_VALUE, RT_LIMIT_RAW AS RT_LIMIT
        FROM IDENTIFIER(:v_t_bind)
        WHERE IS_CONFIG_CTG
        QUALIFY ROW_NUMBER() OVER (PARTITION BY TIMESTAMP ORDER BY ABS(TIMESTAMPDIFF(SECOND, TIMESTAMP, RT_INTERVAL)), RT_INTERVAL DESC, RT_VALUE_RAW DESC) = 1
    ),
    -- Sensitivity factors at each cpnode for this shift (shared by wind and solar).
    CurtailSens AS (
        SELECT CPNODEID, PSENS
        FROM SHIFT_FACTORS.DBO.CPNODE_SHIFTS
        WHERE ISOMARKETID = :p_ISO_MARKET_ID and PSENSHIFTID = :v_psenshiftid
    ),
   -- One pass over the resource adequacy report for both fuels.
    RenewableUnits AS (
        SELECT UNIT_CODE,
               CASE WHEN FUEL ILIKE ''%WIND%'' THEN ''WIND'' ELSE ''SOLAR'' END AS FUEL_TYPE
        FROM AW.DBO.ERCOT_RESOURCE_ADEQUACY_REPORT_VIEW
        WHERE UNIT_CODE != ''NA''
          AND (FUEL ILIKE ''%WIND%'' OR FUEL ILIKE ''%SOLAR%'')
        QUALIFY ROW_NUMBER() OVER (PARTITION BY UNIT_CODE ORDER BY report_date DESC) = 1
    ),
    -- One pass over SCED for both fuels, curtailment weighted by sensitivity,
    -- summed per 5-minute timestamp per fuel. Window shifted -30 min to match TMP_INJECTION_FLOW.
    CurtailmentPerTs AS (
        SELECT
            gr.TimeStamp,
            ru.FUEL_TYPE,
            SUM(GREATEST(gr.HSL - gr.BasePoint, 0) * s.PSENS) AS Impact
        FROM AW.DBO.ISOERCOTSCEDGEN g
        JOIN AW.DBO.ISOERCOTSCEDGENRESOURCE gr ON g.genId = gr.genID
        JOIN RenewableUnits ru ON g.ResourceName = ru.UNIT_CODE
        JOIN CurtailSens s ON g.cpnodeid = s.CPNODEID
        WHERE gr.TimeStamp >= DATEADD(''MINUTE'', -30, :v_actual_start::TIMESTAMP_NTZ)
          AND gr.TimeStamp <  DATEADD(''MINUTE'', -30, DATEADD(''DAY'', 1, :v_actual_end)::TIMESTAMP_NTZ)
          AND :P_INCLUDE_CURTAILMENT = TRUE
        GROUP BY gr.TimeStamp, ru.FUEL_TYPE
    ),
    -- Nearest SCED run to the snapshot within +/-30 min, per fuel.
    CurtailAtSnapshot AS (
        SELECT f.TIMESTAMP, c.TimeStamp AS SCED_RUN, c.FUEL_TYPE, c.Impact
        FROM IDENTIFIER(:v_t_flow) f
        JOIN CurtailmentPerTs c ON c.TimeStamp BETWEEN DATEADD(''MINUTE'', -30, f.TIMESTAMP) AND DATEADD(''MINUTE'', 30, f.TIMESTAMP)
        QUALIFY ROW_NUMBER() OVER (PARTITION BY f.TIMESTAMP, c.FUEL_TYPE ORDER BY ABS(TIMESTAMPDIFF(SECOND, f.TIMESTAMP, c.TimeStamp)), c.TimeStamp DESC) = 1
    ),
    WindImpact  AS (SELECT TIMESTAMP, SCED_RUN, Impact AS WIND_IMPACT  FROM CurtailAtSnapshot WHERE FUEL_TYPE = ''WIND''),
    SolarImpact AS (SELECT TIMESTAMP, SCED_RUN, Impact AS SOLAR_IMPACT FROM CurtailAtSnapshot WHERE FUEL_TYPE = ''SOLAR'')

    SELECT
        :P_CONFIG_ID AS CONFIG_ID,
        f.TIMESTAMP,
        ROUND(f.FLOW + COALESCE(pf.PAR_FLOW, 0), 2) AS INJECTION_FLOW,
        ROUND(COALESCE(d.DAM_RATE_B, :v_default_rate_b), 2) AS DAM_RATE_B,
        ROUND(COALESCE(d.DAM_RATE_B, :v_default_rate_b) - ABS(f.FLOW + COALESCE(pf.PAR_FLOW, 0)), 2) AS HEADROOM,
        ROUND(COALESCE(rt_dr.REALTIME_RATE_B, :v_default_rate_b_rt, d.DAM_RATE_B, :v_default_rate_b), 2) AS REALTIME_RATE_B,
        ROUND(COALESCE(rt_dr.REALTIME_RATE_B, :v_default_rate_b_rt, d.DAM_RATE_B, :v_default_rate_b)
      - ABS(f.FLOW + COALESCE(pf.PAR_FLOW, 0)), 2) AS HEADROOM_RT,
        ROUND(r.RT_VALUE, 2) AS RT_CONSTRAINT_VALUE,
        ROUND(r.RT_LIMIT, 2) AS RT_CONSTRAINT_LIMIT,
        ROUND(r.RT_LIMIT - r.RT_VALUE, 2) AS RT_ACTUAL_HEADROOM,
        r.RT_INTERVAL,
        CASE WHEN :P_INCLUDE_CURTAILMENT THEN ROUND(COALESCE(wi.WIND_IMPACT, 0), 2) ELSE NULL END AS WIND_IMPACT,
        CASE WHEN :P_INCLUDE_CURTAILMENT THEN ROUND(COALESCE(si.SOLAR_IMPACT, 0), 2) ELSE NULL END AS SOLAR_IMPACT,
        CASE WHEN :P_INCLUDE_CURTAILMENT
         THEN ROUND((COALESCE(rt_dr.REALTIME_RATE_B, :v_default_rate_b_rt, d.DAM_RATE_B, :v_default_rate_b)
               - ABS(f.FLOW + COALESCE(pf.PAR_FLOW, 0)))
              - (COALESCE(wi.WIND_IMPACT, 0) + COALESCE(si.SOLAR_IMPACT, 0)), 2)
         ELSE NULL END AS HEADROOM_AFTER_CURTAILMENT,
        CASE WHEN :P_INCLUDE_CURTAILMENT
             THEN ROUND((COALESCE(d.DAM_RATE_B, :v_default_rate_b) - ABS(f.FLOW + COALESCE(pf.PAR_FLOW, 0)))
                  - COALESCE(wi.WIND_IMPACT, 0), 2)
             ELSE NULL END AS HEADROOM_DAM_WIND_CURTAILMENT,
        CASE WHEN :P_INCLUDE_CURTAILMENT
             THEN ROUND((COALESCE(d.DAM_RATE_B, :v_default_rate_b) - ABS(f.FLOW + COALESCE(pf.PAR_FLOW, 0)))
                  - COALESCE(si.SOLAR_IMPACT, 0), 2)
             ELSE NULL END AS HEADROOM_DAM_SOLAR_CURTAILMENT,
        :v_psenshiftid AS PSENSHIFTID
    FROM IDENTIFIER(:v_t_flow) f
    LEFT JOIN ParInjectionFlow pf ON pf.HOUR_START = f.HOUR_BUCKET
    LEFT JOIN DAMLimits d ON d.HOUR_START = f.HOUR_BUCKET
    LEFT JOIN RTDynamicRating rt_dr ON rt_dr.TIMESTAMP = f.TIMESTAMP
    LEFT JOIN RTConstraint r ON r.TIMESTAMP = f.TIMESTAMP
    LEFT JOIN WindImpact wi ON wi.TIMESTAMP = f.TIMESTAMP
    LEFT JOIN SolarImpact si ON si.TIMESTAMP = f.TIMESTAMP
    WHERE NOT EXISTS (
        SELECT 1 FROM FLOW_ANALYSIS.FAST_SCAN_RESULTS existing
        WHERE existing.CONFIG_ID = :P_CONFIG_ID AND existing.TIMESTAMP = f.TIMESTAMP
    );

    v_rows_inserted := SQLROWCOUNT;

    -- 8. Refresh FAST_SCAN_RT_CONSTRAINTS from the same TMP_BINDING_ROWS scan (was: CALL
    -- SP_LOAD_FAST_SCAN_RT_CONSTRAINTS, now folded in -- same delete-then-insert, same columns).
    DELETE FROM FLOW_ANALYSIS.FAST_SCAN_RT_CONSTRAINTS
     WHERE CONFIG_ID = :P_CONFIG_ID
       AND TIMESTAMP >= DATEADD(''MINUTE'', -30, :v_actual_start::TIMESTAMP_NTZ)
       AND TIMESTAMP <  DATEADD(''MINUTE'', -30, DATEADD(''DAY'', 1, :v_actual_end)::TIMESTAMP_NTZ);

    INSERT INTO FLOW_ANALYSIS.FAST_SCAN_RT_CONSTRAINTS (
        CONFIG_ID, TIMESTAMP, RT_INTERVAL, CONTINGENCY, IS_CONFIG_CTG,
        CONSTRAINT_NAME, RT_CONSTRAINT_VALUE, RT_CONSTRAINT_LIMIT, RT_ACTUAL_HEADROOM
    )
    SELECT :P_CONFIG_ID, TIMESTAMP, RT_INTERVAL, CONTINGENCY, IS_CONFIG_CTG,
           CONSTRAINT_NAME, RT_CONSTRAINT_VALUE, RT_CONSTRAINT_LIMIT, RT_ACTUAL_HEADROOM
    FROM IDENTIFIER(:v_t_bind);

    -- 10 (before 9 on purpose: nothing below needs them). Drop this config''s working tables.
    DROP TABLE IF EXISTS IDENTIFIER(:v_t_shifts);
    DROP TABLE IF EXISTS IDENTIFIER(:v_t_flow);
    DROP TABLE IF EXISTS IDENTIFIER(:v_t_bind);
    IF (v_own_snap) THEN
        DROP TABLE IF EXISTS IDENTIFIER(:v_t_snap);
    END IF;

    -- 9. Log the run. SUCCESS = first scan of the config (any mode); APPENDED / REPLACED = rows existed
    --    and the mode said what to do with them, so the log can be read without the mode argument.
    v_status := IFF(v_existing_row_count = 0, ''SUCCESS'', IFF(v_mode = ''REPLACE'', ''REPLACED'', ''APPENDED''));
    INSERT INTO FLOW_ANALYSIS.FAST_SCAN_RUN_LOG (CONFIG_ID, START_DATE, END_DATE, ROWS_INSERTED, STATUS)
    VALUES (:P_CONFIG_ID, :v_actual_start, :v_actual_end, :v_rows_inserted, :v_status);

    v_elapsed_ms := DATEDIFF(''millisecond'', v_start_time, CURRENT_TIMESTAMP());

    RETURN OBJECT_CONSTRUCT(
        ''status'', :v_status,
        ''mode'', :v_mode,
        ''config_id'', :P_CONFIG_ID,
        ''psenShiftID'', :v_psenshiftid,
        ''branch_label'', :v_branch_label,
        ''include_curtailment'', :P_INCLUDE_CURTAILMENT,
        ''date_range'', :v_actual_start || '' to '' || :v_actual_end,
        ''rows_inserted'', :v_rows_inserted,
        ''run_ms'', :v_elapsed_ms,
        ''v_wh_name'', :v_wh_name
    );

EXCEPTION
    WHEN OTHER THEN
        INSERT INTO FLOW_ANALYSIS.FAST_SCAN_RUN_LOG (CONFIG_ID, START_DATE, END_DATE, STATUS, ERROR_MESSAGE)
        VALUES (:P_CONFIG_ID, :v_actual_start, :v_actual_end, ''FAILED'', :SQLERRM);
        -- the names are assigned on the first lines of BEGIN, so they are set for any failure that can reach here
        IF (v_t_shifts IS NOT NULL) THEN
            DROP TABLE IF EXISTS IDENTIFIER(:v_t_shifts);
            DROP TABLE IF EXISTS IDENTIFIER(:v_t_flow);
            DROP TABLE IF EXISTS IDENTIFIER(:v_t_bind);
        END IF;
        IF (v_own_snap AND v_t_snap IS NOT NULL) THEN
            DROP TABLE IF EXISTS IDENTIFIER(:v_t_snap);
        END IF;
        RETURN OBJECT_CONSTRUCT(''status'', ''FAILED'', ''error'', :SQLERRM);
END;
';
