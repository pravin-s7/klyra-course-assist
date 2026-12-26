"""Ingestion phase: parse + index a subject's source documents."""
from __future__ import annotations

from typing import Any


def run_ingestion(
    subject: str, 
    week: int | None = None, 
    categories: list[str] | None = None, 
    file_path: str | None = None,
    delete_file: str | None = None,
    force: bool = False
) -> Any:
    from pathlib import Path
    from klyra.tools import vector_store
    from klyra.utils import fs

    subject = fs.validate_subject(subject)
    fs.check_subject_exists(subject)

    if delete_file:
        print(f"Deleting {delete_file} from index...")
        sdir = fs.subject_dir(subject).resolve()
        raw_p = Path(delete_file)
        resolved_p = raw_p.resolve() if raw_p.is_absolute() else (Path.cwd() / raw_p).resolve()
        candidate_keys = {str(delete_file)}
        if resolved_p.is_relative_to(sdir):
            rel_sdir = resolved_p.relative_to(sdir).as_posix()
            candidate_keys.update(
                {
                    f"docs/{subject}/{rel_sdir}",
                    f"{subject}/{rel_sdir}",
                    rel_sdir,
                    resolved_p.name,
                }
            )
        for col_fn in (
            vector_store.parsed_collection_name,
            vector_store.syllabus_collection_name,
            vector_store.pyq_collection_name,
            vector_store.images_collection_name,
        ):
            col_name = col_fn(subject)
            for key_cand in candidate_keys:
                vector_store.delete_by_source_file(col_name, key_cand)
        for key_cand in candidate_keys:
            fs.remove_from_manifest(subject, key_cand)
        print("Deletion complete.")
        return

    from klyra.crews.ingestion_crew.ingestion_crew import IngestionCrew
    from klyra.services.skill_service import ensure_subject_skill

    ensure_subject_skill(subject)
    categories_str = ",".join(categories) if categories else ""

    with fs.crewai_storage_context(f".db/{subject}"):
        crew = IngestionCrew().crew()
        print(f"Starting ingestion for subject={subject}...")
        return crew.kickoff(
            inputs={
                "subject": subject,
                "week_filter": week,
                "categories_filter": categories_str,
                "file_path": file_path if file_path else "",
                "force": force,
            }
        )
