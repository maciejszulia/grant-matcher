FROM python:3.13-slim
WORKDIR /app
COPY grant_matcher ./grant_matcher
COPY data/grants.jsonl ./data/grants.jsonl
ENV GRANT_MATCHER_HOST=0.0.0.0 GRANT_MATCHER_PORT=8080 GRANTS_DB=/data/grants.db
RUN mkdir /data && chown nobody /data
VOLUME /data
EXPOSE 8080
USER nobody
CMD ["python", "-m", "grant_matcher.server"]
