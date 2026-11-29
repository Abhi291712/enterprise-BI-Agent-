"""Report worker: renders approved-for-drafting reports from stored, already-authorized results.

Deliberately has NO warehouse access: it imports neither the executor nor a database
driver, and its IAM role (Terraform `report_worker`) allows only SQS, S3 and KMS. Queries
run in the user's session through the executor; the worker only formats their output.

    python -m bi_agent.report_worker      # consumes BI_AGENT_REPORT_QUEUE_URL (needs boto3)
"""

from __future__ import annotations

import html
import json
import os


def render(title: str, sections: list[dict]) -> str:
    """sections: [{"heading", "snapshot_id", "query_ids", "columns", "rows"}] from the result store."""
    parts = []
    for s in sections:
        head = "".join(f"<th>{html.escape(str(c))}</th>" for c in s["columns"])
        body = "".join("<tr>" + "".join(f"<td>{html.escape(str(r.get(c)))}</td>" for c in s["columns"]) + "</tr>"
                       for r in s["rows"][:50])
        queries = html.escape(", ".join(s["query_ids"]))
        parts.append(f"<section><h2>{html.escape(s['heading'])}</h2>"
                     f"<p>Snapshot {html.escape(s['snapshot_id'])} · queries {queries}</p>"
                     f"<table><tr>{head}</tr>{body}</table></section>")
    return (f"<html><head><title>{html.escape(title)}</title></head><body><h1>{html.escape(title)}</h1>"
            "<p><strong>DRAFT - not approved for distribution.</strong></p>" + "".join(parts) + "</body></html>")


def main() -> None:  # pragma: no cover - needs AWS
    import boto3

    sqs, s3 = boto3.client("sqs"), boto3.client("s3")
    queue, bucket = os.environ["BI_AGENT_REPORT_QUEUE_URL"], os.environ["BI_AGENT_ARTIFACT_BUCKET"]
    while True:
        resp = sqs.receive_message(QueueUrl=queue, MaxNumberOfMessages=1, WaitTimeSeconds=20)
        for m in resp.get("Messages", []):
            job = json.loads(m["Body"])
            sections = [json.loads(s3.get_object(Bucket=bucket, Key=f"results/{rid}.json")["Body"].read())
                        for rid in job["result_ids"]]
            s3.put_object(Bucket=bucket, Key=f"reports/{job['report_id']}.html",
                          Body=render(job["title"], sections).encode(), ContentType="text/html")
            sqs.delete_message(QueueUrl=queue, ReceiptHandle=m["ReceiptHandle"])


if __name__ == "__main__":  # pragma: no cover
    main()
