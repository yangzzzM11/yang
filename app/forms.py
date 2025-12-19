from django import forms


class RegisterForm(forms.Form):
    username = forms.CharField(max_length=150, label='用户名', widget=forms.TextInput(attrs={'class': 'form-control'}))
    password = forms.CharField(max_length=128, label='密码', widget=forms.PasswordInput(attrs={'class': 'form-control'}))
    confirm_password = forms.CharField(max_length=128, label='确认密码', widget=forms.PasswordInput(attrs={'class': 'form-control'}))

    def clean(self):
        cleaned = super().clean()
        p = cleaned.get('password')
        cp = cleaned.get('confirm_password')
        if p and cp and p != cp:
            raise forms.ValidationError('两次输入的密码不一致')
        return cleaned
