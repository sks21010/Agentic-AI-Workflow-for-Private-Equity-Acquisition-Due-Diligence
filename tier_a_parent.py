"""Parent coordinator for Tier A routing, specialist extraction, and persistence."""

import argparse

import classify
import parse
import records


def run(local_file=None, document_filter=None, force=False, persist=True,
        persist_limit_documents=None):
    if local_file and document_filter:
        raise ValueError("Choose either a local file to parse or an existing parsed document filter.")

    if local_file:
        parsed_documents = parse.main(local_file=local_file)
        if not parsed_documents:
            return []
        document_filter = parsed_documents[0]["doc_id"]

    classifications = classify.main(force=force, document_filter=document_filter)
    for result in classifications:
        classification = result.get("classification", {})
        print(f"Parent routed {result['doc_id']} to: "
              f"{', '.join(classification.get('specialists', [])) or 'no specialist'}")

    return records.main(
        force=force,
        persist=persist,
        persist_limit_documents=persist_limit_documents,
        document_filter=document_filter,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--file", help="Parse and process one existing file under data/")
    parser.add_argument("--document", help="Process a matching document already in parsed/pages.jsonl")
    parser.add_argument("--force", action="store_true", help="Refresh classification and extraction")
    parser.add_argument("--skip-database", action="store_true", help="Extract records without PostgreSQL writes")
    parser.add_argument("--persist-limit-documents", type=int,
                        help="Persist only the first N selected documents")
    args = parser.parse_args()
    if args.persist_limit_documents is not None and args.persist_limit_documents < 1:
        parser.error("--persist-limit-documents must be greater than zero")
    try:
        run(local_file=args.file,
            document_filter=args.document,
            force=args.force,
            persist=not args.skip_database,
            persist_limit_documents=args.persist_limit_documents)
    except ValueError as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()