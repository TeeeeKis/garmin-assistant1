"""Значения raw_payloads.endpoint: договор между collector и normalizer.

Пути взяты из Swagger Garmin Connect Personal API 1.0.0 (прочитан 2026-12-25).
Что лежит в payload_json для каждого пути, описано в DECISIONS.md, решение 3.
"""

SLEEP = "/sleep-service/sleep/dailySleepSummariesByDate"
HRV = "/hrv-service/hrv/daily/{fromDate}/{toDate}"
DAILY_SUMMARY = "/usersummary-service/usersummary/daily"
ACTIVITIES = "/activitylist-service/activities/search/activities"

ALL = (SLEEP, HRV, DAILY_SUMMARY, ACTIVITIES)
