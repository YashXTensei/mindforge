"""
Management command to re-chunk and re-embed existing completed Notes without
re-running Gemini topic/graph/contradiction extraction.

Usage:
  python manage.py reindex_chunks              # Reindex all completed notes
  python manage.py reindex_chunks --note-id 397
  python manage.py reindex_chunks --user yash
"""

from django.contrib.contenttypes.models import ContentType
from django.core.management.base import BaseCommand
from django.db import transaction

from notes.models import Note
from rag.chunking import chunk_text
from rag.embeddings import generate_embeddings
from rag.extraction import build_metadata_header, extract_text_from_note
from rag.models import Chunk
from rag.tasks import build_embedding_inputs


class Command(BaseCommand):
    help = 'Re-chunk and re-embed existing completed Notes with title/category/tag metadata.'

    def add_arguments(self, parser):
        parser.add_argument('--note-id', type=int, help='Reindex a single note by ID')
        parser.add_argument('--user', type=str, help='Limit to notes owned by username')
        parser.add_argument('--dry-run', action='store_true', help='Preview notes without updating chunks')

    def handle(self, *args, **options):
        qs = (
            Note.objects
            .filter(processing_status='completed')
            .select_related('category', 'user')
            .prefetch_related('tags')
            .order_by('id')
        )

        if options.get('note_id'):
            qs = qs.filter(id=options['note_id'])
        if options.get('user'):
            qs = qs.filter(user__username=options['user'])

        notes = list(qs)
        if not notes:
            self.stdout.write(self.style.WARNING('No matching completed notes found.'))
            return

        note_ctype = ContentType.objects.get_for_model(Note)
        updated = 0
        skipped = 0
        failed = 0

        for note in notes:
            pages = extract_text_from_note(note)
            if not pages:
                skipped += 1
                continue

            chunks = chunk_text(pages)
            if not chunks:
                skipped += 1
                continue

            if options.get('dry_run'):
                self.stdout.write(
                    f"[DRY-RUN] Note #{note.id} ({note.title}) -> {len(chunks)} chunk(s)"
                )
                updated += 1
                continue

            try:
                header = build_metadata_header(note)
                embedding_inputs = build_embedding_inputs(
                    chunks, header, header_in_first_chunk=True
                )
                embeddings = generate_embeddings(embedding_inputs)

                chunk_objects = [
                    Chunk(
                        content_type=note_ctype,
                        object_id=note.id,
                        content=chunk_data['content'],
                        embedding=embedding,
                        chunk_index=chunk_data['chunk_index'],
                        source_title=note.title,
                        metadata=chunk_data['metadata'],
                        user=note.user,
                    )
                    for chunk_data, embedding in zip(chunks, embeddings)
                ]

                with transaction.atomic():
                    Chunk.objects.filter(
                        content_type=note_ctype, object_id=note.id
                    ).delete()
                    Chunk.objects.bulk_create(chunk_objects)

                updated += 1
                self.stdout.write(
                    self.style.SUCCESS(
                        f"Reindexed Note #{note.id} ({note.title}) -> {len(chunk_objects)} chunk(s)"
                    )
                )
            except Exception as exc:
                failed += 1
                self.stderr.write(
                    self.style.ERROR(f"Failed Note #{note.id} ({note.title}): {exc}")
                )

        self.stdout.write(
            f"Done. updated={updated}, skipped={skipped}, failed={failed}"
        )
