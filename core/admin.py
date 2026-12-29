from django.contrib import admin
from django.contrib.auth.admin import UserAdmin
from .models import (
    CustomUser, Course, Module, Lesson, Quiz, UserProgress,
    UserCourse, ChatSession, ChatMessage, DailyActivity, CourseReport, BlockedAuthor,
    PaymeOrder,
)

@admin.register(CustomUser)
class CustomUserAdmin(UserAdmin):
    list_display = ['username', 'email', 'first_name', 'last_name', 'preferred_language', 'age','date_joined']
    fieldsets = UserAdmin.fieldsets + (
        ('Additional Info', {'fields': ('phone_number', 'age', 'preferred_language')}),
    )
    add_fieldsets = UserAdmin.add_fieldsets + (
        ('Additional Info', {'fields': ('phone_number', 'age', 'preferred_language')}),
    )

@admin.register(Course)
class CourseAdmin(admin.ModelAdmin):
    list_display = ['title', 'language', 'created_at']
    list_filter = ['language', 'created_at']
    search_fields = ['title', 'description']

@admin.register(Module)
class ModuleAdmin(admin.ModelAdmin):
    list_display = ['title', 'course', 'order']
    list_filter = ['course']
    ordering = ['course', 'order']

@admin.register(Lesson)
class LessonAdmin(admin.ModelAdmin):
    list_display = ['title', 'module', 'order']
    list_filter = ['module__course']
    ordering = ['module', 'order']

@admin.register(Quiz)
class QuizAdmin(admin.ModelAdmin):
    list_display = ['lesson', 'question']
    list_filter = ['lesson__module__course']

@admin.register(UserProgress)
class UserProgressAdmin(admin.ModelAdmin):
    list_display = ['user', 'lesson', 'is_completed', 'score', 'completed_at']
    list_filter = ['is_completed', 'user']
    search_fields = ['user__username', 'lesson__title']

@admin.register(UserCourse)
class UserCourseAdmin(admin.ModelAdmin):
    list_display = ['user', 'course', 'enrolled_at']
    list_filter = ['enrolled_at', 'course']
    search_fields = ['user__username', 'course__title']

@admin.register(ChatMessage)
class ChatMessageAdmin(admin.ModelAdmin):
    list_display = ['user', 'is_user', 'message_preview', 'created_at']
    list_filter = ['is_user', 'created_at']
    search_fields = ['user__username', 'message']

    def message_preview(self, obj):
        return obj.message[:50] + '...' if len(obj.message) > 50 else obj.message
    message_preview.short_description = 'Message'


@admin.register(DailyActivity)
class DailyActivityAdmin(admin.ModelAdmin):
    list_display = ['user', 'date', 'lessons_completed', 'quizzes_correct', 'chats_sent', 'practice_completed']
    list_filter = ['date']


@admin.register(CourseReport)
class CourseReportAdmin(admin.ModelAdmin):
    list_display = ['course', 'reporter', 'reason', 'created_at']
    list_filter = ['reason', 'created_at']
    search_fields = ['course__title', 'reporter__username', 'details']


@admin.register(BlockedAuthor)
class BlockedAuthorAdmin(admin.ModelAdmin):
    list_display = ['user', 'blocked_user', 'created_at']
    search_fields = ['user__username', 'blocked_user__username']


@admin.register(ChatSession)
class ChatSessionAdmin(admin.ModelAdmin):
    list_display = ['title', 'user', 'created_course', 'updated_at']
    search_fields = ['title', 'user__username']


class ReadOnlyAdmin(admin.ModelAdmin):
    """Payment records are evidence: they change only through the payment flow."""

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(PaymeOrder)
class PaymeOrderAdmin(ReadOnlyAdmin):
    list_display = ['id', 'user', 'product_id', 'amount_uzs', 'status', 'is_test', 'created_at', 'paid_at', 'receipt_id']
    list_filter = ['status', 'is_test', 'product_id', 'created_at']
    search_fields = ['=id', 'user__username', 'receipt_id']
    list_select_related = ['user']

    @admin.display(description="Amount (so'm)", ordering='amount')
    def amount_uzs(self, obj):
        return f'{obj.amount / 100:,.0f}'.replace(',', ' ')
