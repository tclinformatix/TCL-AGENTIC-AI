from django.db import models
from django.utils.timezone import now

# Create your models here.
class Session(models.Model):
    user_id = models.CharField(max_length=200,db_index=True)
    company_id = models.CharField(max_length=200)
    date = models.DateField(default=now().date(), db_index=True)
    session_number = models.PositiveSmallIntegerField(default=1)
    is_active      = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("user_id", "date", "session_number")

class Message(models.Model):
    ROLE_CHOICES = [("user", "User"), ("assistant", "Assistant"), ("tool", "Tool")]
    session = models.ForeignKey(Session, on_delete=models.CASCADE, related_name="messages")
    role = models.CharField(max_length=16, choices=ROLE_CHOICES)
    content = models.TextField()
    tool_call_id = models.CharField(max_length=64, blank=True)
    tool_calls = models.JSONField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at"]