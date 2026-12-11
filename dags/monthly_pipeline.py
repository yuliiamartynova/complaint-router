from datetime import datetime

from airflow.sdk import Param, dag, get_current_context, task
from airflow.timetables.interval import CronDataIntervalTimetable


def _interval():
    ctx = get_current_context()
    return ctx["data_interval_start"].date(), ctx["data_interval_end"].date()


@dag(
    dag_id="monthly_pipeline",
    schedule=CronDataIntervalTimetable("0 0 1 * *", timezone="UTC"),
    start_date=datetime(2025, 1, 1),
    end_date=datetime(2026, 7, 1),
    catchup=True,
    max_active_runs=1,
    params={"raw_dir": Param("raw", enum=["raw", "bad"])},
    tags=["complaint-router"],
)
def monthly_pipeline():
    @task
    def extract(params=None) -> dict:
        from complaint_router import pipeline

        start, end = _interval()
        return pipeline.extract(start, end, params["raw_dir"])

    @task
    def validate() -> dict:
        from complaint_router import pipeline

        return pipeline.validate(_interval()[0])

    @task
    def transform() -> dict:
        from complaint_router import pipeline

        return pipeline.transform(_interval()[0])

    @task
    def quality_check() -> dict:
        from complaint_router import pipeline

        return pipeline.quality_check(_interval()[0])

    @task
    def load() -> dict:
        from complaint_router import pipeline

        return pipeline.load(_interval()[0])

    @task
    def build_features() -> dict:
        from complaint_router import pipeline

        return pipeline.build_features(_interval()[0])

    extract() >> validate() >> transform() >> quality_check() >> load() >> build_features()


monthly_pipeline()
