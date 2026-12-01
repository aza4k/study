from django.urls import path, include
from rest_framework.routers import DefaultRouter
from rest_framework_simplejwt.views import TokenRefreshView
from . import views

router = DefaultRouter()
router.register(r'courses', views.CourseViewSet, basename='course')
router.register(r'lessons', views.LessonViewSet, basename='lesson')

urlpatterns = [
    # Auth
    path('auth/register/', views.RegisterView.as_view(), name='api_register'),
    path('auth/token/', views.CaseInsensitiveTokenObtainPairView.as_view(), name='token_obtain_pair'),
    path('auth/token/refresh/', TokenRefreshView.as_view(), name='token_refresh'),
    path('auth/profile/', views.UserProfileView.as_view(), name='api_profile'),
    path('auth/delete-account/', views.DeleteAccountView.as_view(), name='api_delete_account'),
    path('auth/password-reset/request/', views.PasswordResetRequestView.as_view(), name='api_password_reset_request'),
    path('auth/password-reset/confirm/', views.PasswordResetConfirmView.as_view(), name='api_password_reset_confirm'),

    # Explore & Custom Courses
    path('courses/explore/', views.ExploreCoursesView.as_view(), name='api_explore_courses'),
    path('courses/<int:course_id>/settings/', views.CourseSettingsView.as_view(), name='api_course_settings'),
    path('courses/<int:course_id>/report/', views.ReportCourseView.as_view(), name='api_report_course'),
    path('courses/<int:course_id>/block-author/', views.BlockAuthorView.as_view(), name='api_block_author'),
    path('courses/<int:course_id>/star/', views.ToggleStarCourseView.as_view(), name='api_star_course'),
    path('courses/<int:course_id>/enroll/', views.ToggleEnrollCourseView.as_view(), name='api_enroll_course'),

    # Viewsets
    path('', include(router.urls)),

    # Interactive Lesson Endpoints
    path('lessons/<int:lesson_id>/submit-quiz/', views.SubmitQuizView.as_view(), name='api_submit_quiz'),
    path('lessons/<int:lesson_id>/evaluate-practice/', views.EvaluatePracticeView.as_view(), name='api_evaluate_practice'),
    path('lessons/<int:lesson_id>/ask-ai/', views.LessonAskAIView.as_view(), name='api_lesson_ask_ai'),
    path('practice/blitz/', views.BlitzReviewView.as_view(), name='api_blitz_review'),

    # Chatbot & Generation
    path('chatbot/', views.ChatbotView.as_view(), name='api_chatbot'),
    path('chatbot/sessions/', views.ChatbotSessionsView.as_view(), name='api_chatbot_sessions'),
    path('chatbot/sessions/<int:session_id>/', views.ChatbotSessionDetailView.as_view(), name='api_chatbot_session_detail'),
    path('chatbot/stream/', views.ChatbotStreamView.as_view(), name='api_chatbot_stream'),
    path('chatbot/clear/', views.ClearChatView.as_view(), name='api_clear_chat'),
    path('chatbot/generate-course/', views.GenerateCourseView.as_view(), name='api_generate_course'),
    path('chatbot/generate-pdf-course/', views.UploadPDFCourseView.as_view(), name='api_generate_pdf_course'),

    # Gamification & Business Model
    path('leaderboard/', views.LeaderboardView.as_view(), name='api_leaderboard'),
    path('profile/redeem-xp/', views.RedeemXPView.as_view(), name='api_redeem_xp'),
    path('profile/claim-bonus/', views.ClaimDailyBonusView.as_view(), name='api_claim_bonus'),
    path('profile/claim-quest/', views.ClaimQuestRewardView.as_view(), name='api_claim_quest'),
    path('profile/certificates/', views.CertificatesListView.as_view(), name='api_certificates_list'),
    path('profile/mock-purchase/', views.PurchaseEnergyView.as_view(), name='api_mock_purchase'),
    path('profile/mock-subscribe/', views.SubscribeView.as_view(), name='api_mock_subscribe'),
    path('profile/verify-google-purchase/', views.VerifyGooglePurchaseView.as_view(), name='api_verify_google_purchase'),
    path('profile/verify-apple-purchase/', views.VerifyApplePurchaseView.as_view(), name='api_verify_apple_purchase'),
    path('billing/rtdn/', views.GooglePlayRTDNView.as_view(), name='api_google_play_rtdn'),
    path('courses/<int:course_id>/certificate/', views.CertificateView.as_view(), name='api_certificate'),
]
