from django.contrib import admin
from .models import *

# Register your models here.
@admin.register(Session)
class SessionAdmin(admin.ModelAdmin):
    list_display = ['user_id','date','session_number','is_active','created_at']

@admin.register(Message)
class MessageAdmin(admin.ModelAdmin):
    list_display = ['session','role','content','tool_call_id','tool_calls','created_at']
