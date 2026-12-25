# Airflow plus the churn pipeline, for local use. Build context: backend/pipeline (see compose.yaml).
FROM apache/airflow:slim-3.3.2-python3.10

USER root
# Java 17 for Spark; procps because Spark's launch scripts call `ps`.
RUN apt-get update \
    && apt-get install -y --no-install-recommends openjdk-17-jre-headless procps \
    && rm -rf /var/lib/apt/lists/* \
    && ln -s "$(dirname "$(dirname "$(readlink -f "$(command -v java)")")")" /opt/java \
    && mkdir -p /opt/churn/jars /churn-data /opt/airflow/db \
    && chown -R airflow:0 /opt/churn /churn-data /opt/airflow/db
ENV JAVA_HOME=/opt/java

# The pipeline has its own environment, so its pinned packages and Airflow's can't clash.
COPY requirements.txt /opt/churn/
RUN python -m venv /opt/pipeline \
    && PIP_USER=false /opt/pipeline/bin/pip install --no-cache-dir -r /opt/churn/requirements.txt

USER airflow
WORKDIR /opt/churn
COPY --chown=airflow:0 src ./src
COPY --chown=airflow:0 config ./config
COPY --chown=airflow:0 sql ./sql
# Resolve the Delta and JDBC jars at build time, so tasks start without downloading them.
RUN /opt/pipeline/bin/python -c "from src.ingestion.spark_session import get_spark; get_spark().stop()" \
    && cp ~/.ivy2/jars/*.jar jars/ && rm -rf ~/.ivy2
WORKDIR /opt/airflow
