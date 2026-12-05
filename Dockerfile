FROM python:3.12.12-slim-bookworm
WORKDIR /opt/github-to-sqlite
COPY pyproject.toml README.md LICENSE ./
COPY github_to_sqlite ./github_to_sqlite
RUN pip install --no-cache-dir .
RUN useradd --uid 1000 --create-home mirror
USER mirror
ENTRYPOINT ["github-to-sqlite"]
CMD ["--help"]
