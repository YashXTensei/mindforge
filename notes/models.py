from django.db import models
from django.conf import settings
from taxonomy.models import Category, Tag
from rag.mixins import ProcessingMixin
from django.contrib.contenttypes.fields import GenericRelation

class Note(ProcessingMixin, models.Model):
    """
    User's notes with Markdown content.
    Core content model of MindForge.
    """
    title = models.CharField(max_length=200)
    content = models.TextField(blank=True, default='')
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='notes'
    )
    category = models.ForeignKey(
        Category,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='notes'
    )
    tags = models.ManyToManyField(Tag, blank=True, related_name='notes')
    is_pinned = models.BooleanField(default=False)
    extract_topics = models.BooleanField(default=False, help_text='If True, AI will extract topics for spaced repetition.')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    # Automatically delete related chunks and topic sources when this object is deleted
    chunks = GenericRelation('rag.Chunk')
    topic_sources = GenericRelation('learning.TopicSource')

    class Meta:
        ordering = ['-updated_at']

    def __str__(self):
        return self.title

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._original_content = self.content if self.pk else None
        self._original_title = self.title if self.pk else None
        self._original_category_id = self.category_id if self.pk else None

    def save(self, *args, **kwargs):
        if self.pk:
            self._content_changed = self.content != self._original_content
            self._title_changed = self.title != self._original_title
            self._category_changed = self.category_id != self._original_category_id
        else:
            self._content_changed = False
            self._title_changed = False
            self._category_changed = False
        super().save(*args, **kwargs)
        self._original_content = self.content
        self._original_title = self.title
        self._original_category_id = self.category_id