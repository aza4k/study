import json
from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse

from core.models import ChatMessage, ChatSession, Course, CustomUser


class WebChatTests(TestCase):
    def setUp(self):
        self.user = CustomUser.objects.create_user('w', password='pw12345!x', energy=30)
        self.client.force_login(self.user)

    def send(self, text, sid, reply):
        with patch('core.views.chatbot_response', return_value=reply):
            return self.client.post(reverse('send_message'), {'message': text, 'session_id': sid}).json()

    def test_flow(self):
        page = self.client.get(reverse('chatbot'))
        self.assertEqual(page.status_code, 200)
        sid = page.context['active_session'].id
        first = self.send('<b>hi</b>', sid, 'Goal?\nTOPIC_CLEAR: Python')
        self.assertFalse(first['topic_clear'])
        self.assertNotIn('TOPIC_CLEAR', first['bot_message'])
        second = self.send('backend', sid, 'Great\nTOPIC_CLEAR: Python Backend')
        self.assertEqual(second['topic'], 'Python Backend')
        page = self.client.get(reverse('chatbot') + f'?session={sid}')
        self.assertEqual(page.context['pending_topic'], 'Python Backend')
        self.assertNotIn(b'<b>hi</b>', page.content)

        course = Course.objects.create(title='PB', description='d', creator=self.user)
        with patch('core.views.generate_course_from_ai', return_value=course):
            r = self.client.post(reverse('generate_course'), {'topic': 'Python Backend', 'session_id': sid})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(ChatSession.objects.get(id=sid).created_course, course)
        self.assertContains(self.client.get(reverse('chatbot') + f'?session={sid}'), f'/course/{course.id}/')
        self.assertContains(self.client.get(reverse('dashboard')), reverse('chatbot'))

        self.client.post(reverse('new_chat_session'))
        self.assertEqual(ChatSession.objects.filter(user=self.user).count(), 2)
        self.client.post(reverse('clear_chat_history'), {'session_id': sid})
        self.assertFalse(ChatMessage.objects.filter(session_id=sid).exists())
        self.assertEqual(ChatSession.objects.filter(user=self.user).count(), 1)

    def test_foreign_session_not_readable(self):
        other = CustomUser.objects.create_user('o', password='pw12345!x')
        theirs = ChatSession.objects.create(user=other, title='secret')
        page = self.client.get(reverse('chatbot') + f'?session={theirs.id}')
        self.assertNotEqual(page.context['active_session'].id, theirs.id)

    def stream(self, chunks, text='hello'):
        sid = self.client.get(reverse('chatbot')).context['active_session'].id
        with patch('core.views.chatbot_response_stream', return_value=iter(chunks)):
            res = self.client.post(reverse('stream_message'), {'message': text, 'session_id': sid})
            body = b''.join(res.streaming_content).decode()
        return [json.loads(e[6:]) for e in body.split('\n\n') if e]

    def test_stream_hides_marker_and_charges_once(self):
        self.stream(['Goal?'])
        events = self.stream(['Great! ', 'Ready?\nTOP', 'IC_CLEAR: Py', 'thon'])
        shown = ''.join(e.get('delta', '') for e in events)
        self.assertNotIn('TOP', shown)
        self.assertEqual(shown.strip(), 'Great! Ready?')
        self.assertEqual(events[-1]['topic'], 'Python')
        self.user.refresh_from_db()
        self.assertEqual(self.user.energy, 28)
        self.assertEqual(ChatMessage.objects.filter(user=self.user).count(), 4)

    def test_stream_error_is_free_and_leaves_no_message(self):
        events = self.stream(['Half an answ', 'Xatolik yuz berdi.'])
        self.assertTrue(events[-1]['error'])
        self.user.refresh_from_db()
        self.assertEqual(self.user.energy, 30)
        self.assertFalse(ChatMessage.objects.filter(user=self.user).exists())

    def test_leaving_mid_reply_keeps_and_charges_it(self):
        with patch('core.views.chatbot_response_stream', return_value=iter(['One ', 'two'])):
            res = self.client.post(reverse('stream_message'), {'message': 'hi'})
            next(iter(res.streaming_content))
            res.close()
        self.user.refresh_from_db()
        self.assertEqual(self.user.energy, 29)
        self.assertEqual(ChatMessage.objects.filter(user=self.user, is_user=False).count(), 1)

    def test_stream_respects_energy_and_login(self):
        CustomUser.objects.filter(pk=self.user.pk).update(energy=0)
        self.assertEqual(self.client.post(reverse('stream_message'), {'message': 'hi'}).status_code, 400)
        self.client.logout()
        self.assertEqual(self.client.post(reverse('stream_message'), {'message': 'hi'}).status_code, 302)
