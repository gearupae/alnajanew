"""Allow login with Django username or the user's email address."""
from django.contrib.auth.backends import ModelBackend
from django.contrib.auth import get_user_model


class EmailOrUsernameModelBackend(ModelBackend):
    def authenticate(self, request, username=None, password=None, **kwargs):
        if username is None or password is None:
            return None

        User = get_user_model()
        ident = username.strip()
        user = User.objects.filter(username__iexact=ident).first()
        if user is None and '@' in ident:
            matches = User.objects.filter(email__iexact=ident)
            if matches.count() == 1:
                user = matches.first()
        if user is None:
            return None
        if user.check_password(password) and self.user_can_authenticate(user):
            return user
        return None
