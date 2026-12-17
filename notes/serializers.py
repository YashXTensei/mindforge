from django.db import transaction
from rest_framework import serializers
from .models import Note
from taxonomy.serializers import CategorySerializer, TagSerializer  # <-- taxonomy se!
from taxonomy.models import Category, Tag  # <-- models bhi taxonomy se


class NoteSerializer(serializers.ModelSerializer):
    category_detail = CategorySerializer(source='category', read_only=True)
    tags_detail = TagSerializer(source='tags', many=True, read_only=True)

    process_with_ai = serializers.BooleanField(write_only=True, default=True)

    class Meta:
        model = Note
        fields = [
            'id', 'title', 'content', 'category', 'category_detail',
            'tags', 'tags_detail', 'is_pinned', 'extract_topics', 'processing_status',
            'process_with_ai', 'created_at', 'updated_at'
        ]
        read_only_fields = ['id', 'processing_status', 'created_at', 'updated_at']

    def create(self, validated_data):
        process_with_ai = validated_data.pop('process_with_ai', True)
        tags = validated_data.pop('tags', None)
        with transaction.atomic():
            note = Note(**validated_data)
            if not process_with_ai:
                note._skip_auto_process = True
            note.save()
            # Set tags (M2M) inside the same transaction so on_commit sees them
            if tags is not None:
                note.tags.set(tags)
        return note

    def update(self, instance, validated_data):
        process_with_ai = validated_data.pop('process_with_ai', True)
        old_extract_topics = instance.extract_topics
        old_status = instance.processing_status
        old_tag_ids = set(instance.tags.values_list('id', flat=True))

        if not process_with_ai:
            instance._skip_auto_process = True

        with transaction.atomic():
            note = super().update(instance, validated_data)
            tags_changed = 'tags' in validated_data and set(note.tags.values_list('id', flat=True)) != old_tag_ids

            if not process_with_ai:
                return note

            if getattr(note, '_reprocess_queued', False):
                return note

            # Re-trigger AI processing when extract_topics enabled, unprocessed->enabled, or tags edited
            if note.extract_topics and not old_extract_topics and note.processing_status == 'completed':
                note.update_status('pending')
            elif old_status == 'unprocessed' and (note.content or '').strip():
                note.update_status('pending')
            elif tags_changed and note.processing_status == 'completed' and (note.content or '').strip():
                note.update_status('pending')

        return note