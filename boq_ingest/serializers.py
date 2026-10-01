"""What a browser is told about an extraction.

The rows carry both halves -- the ERP payload and the review metadata -- and
both cross the wire here, deliberately. That is not the same decision as
`conversations.serializers.InteractionSerializer`, which withholds `tool_name`
and `arguments` because a click must not be able to name an action. Here the
browser *is* the review screen: a person cannot approve rows they cannot see,
and every field shown is one that came out of their own document.

What still does not cross is authority. A row the browser sends back is
re-checked and re-validated server side, and then again by ERP's own spec. The
browser's copy is a proposal, exactly as it was before.
"""
from rest_framework import serializers

from .models import BOQExtraction


class BOQExtractionStatusSerializer(serializers.ModelSerializer):
    """The light one, for polling while it reads."""

    percent = serializers.IntegerField(read_only=True)
    file_name = serializers.CharField(source='attachment.original_name', read_only=True)
    line_count = serializers.SerializerMethodField()

    class Meta:
        model = BOQExtraction
        fields = [
            'id', 'status', 'kind', 'file_name',
            'pages_total', 'pages_done', 'percent',
            'line_count', 'error', 'bulk_job_id', 'created_at',
        ]

    def get_line_count(self, obj):
        return (obj.totals or {}).get('line_count', 0)


class BOQExtractionDetailSerializer(BOQExtractionStatusSerializer):
    """The whole thing, for the review table."""

    class Meta(BOQExtractionStatusSerializer.Meta):
        fields = BOQExtractionStatusSerializer.Meta.fields + [
            'rows', 'totals', 'warnings', 'vision_calls',
        ]


class CommitSerializer(serializers.Serializer):
    """What the review screen sends back when a person approves.

    `rows` is optional and is how an edit reaches the server: the browser sends
    the rows as the person left them, with corrections applied and unwanted
    ones removed. It replaces the stored rows rather than merging, because
    merging would need row identity the document never gave us -- and a
    mis-merge would put a corrected figure on the wrong line.
    """

    #: The **work**, not the BOQ. A BOQ hangs off a work
    #: (`unique_together ['project', 'project_work']`), so the work settles it:
    #: the server finds the BOQ that work already has, or creates one. Asking
    #: the browser for a BOQ code was asking for the thing this import exists
    #: to produce.
    project_code = serializers.CharField(max_length=50)
    project_work_id = serializers.CharField(max_length=50)
    #: Used only when there is no BOQ on that work yet. The browser prefills it
    #: from the work's name; an empty one falls back to the same thing server
    #: side, so a title is never left blank.
    boq_title = serializers.CharField(max_length=120, required=False,
                                      allow_blank=True)
    rows = serializers.ListField(
        child=serializers.DictField(), required=False, allow_empty=False,
    )
    #: The work breakdown for any row that does not carry its own -- the
    #: review screen's "apply to all". Every imported line must end up with
    #: one; see the commit view.
    work_breakdown_code = serializers.CharField(max_length=100, required=False,
                                                allow_blank=True)
    #: Send the rows that still carry a problem anyway. Off by default: the
    #: safe reading of silence is "import what is known good".
    include_flagged = serializers.BooleanField(required=False, default=False)
