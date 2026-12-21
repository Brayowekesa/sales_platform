"""All web forms."""
import re
from flask_wtf import FlaskForm
from flask_wtf.file import FileAllowed, FileField
from wtforms import BooleanField, FloatField, IntegerField, PasswordField, SelectField, StringField, SubmitField, TextAreaField
from wtforms.validators import DataRequired, Email, EqualTo, InputRequired, Length, NumberRange, Optional, Regexp
from shop.categories import PRODUCT_STATUS_LABELS
from shop.roles import HELP as ROLE_HELP, LABELS as ROLE_LABELS, ROLES
from shop.helpers import PRODUCT_CATEGORY_CHOICES


def _strip(value):
    """Phone keyboards add a space after a suggested word; it is never part of a username or email."""
    return value.strip() if value else value


def _digits_only(value):
    return ''.join(value.split()) if value else value       # a code copied as '123 456'


class RegistrationForm(FlaskForm):
    username = StringField('Username', filters=[_strip], validators=[DataRequired(), Length(min=4, max=25),
        Regexp(r'^[A-Za-z0-9._-]+$', message='Use only letters, numbers, dots, dashes and underscores.')])
    email = StringField('Email', filters=[_strip], validators=[DataRequired(), Email()])
    password = PasswordField('Password', validators=[DataRequired(), Length(min=8, message="Use at least 8 characters.")])
    confirm_password = PasswordField('Confirm password', validators=[DataRequired(), EqualTo('password', message='The two passwords are different.')])
    submit = SubmitField('Register')


class LoginForm(FlaskForm):
    # Use email or username to login
    login_identifier = StringField('Username or email', filters=[_strip], validators=[DataRequired()])
    password = PasswordField('Password', validators=[DataRequired()])
    remember = BooleanField('Remember Me')
    submit = SubmitField('Login')


class LoginCodeRequestForm(FlaskForm):
    login_identifier = StringField('Username or email', filters=[_strip], validators=[DataRequired(), Length(max=120)])
    submit = SubmitField('Email me a code')


class LoginCodeForm(FlaskForm):
    code = StringField('Code', filters=[_digits_only], validators=[DataRequired(), Length(min=6, max=6)])
    submit = SubmitField('Log in')


class RequestResetForm(FlaskForm):
    email = StringField('Email', filters=[_strip], validators=[DataRequired(), Email()])
    submit = SubmitField('Request Password Reset')


class ResetPasswordForm(FlaskForm):
    password = PasswordField('Password', validators=[DataRequired(), Length(min=8, message="Use at least 8 characters.")])
    confirm_password = PasswordField('Confirm password', validators=[DataRequired(), EqualTo('password', message='The two passwords are different.')])
    submit = SubmitField('Reset Password')


class ChangePasswordForm(FlaskForm):
    current_password = PasswordField('Current password', validators=[DataRequired(message='Enter the password you use now.')])
    password = PasswordField('New password', validators=[DataRequired(message='Choose a new password.'), Length(min=8, message="Use at least 8 characters.")])
    confirm_password = PasswordField('New password again', validators=[DataRequired(message='Type the new password again.'), EqualTo('password', message='The two passwords are different.')])
    submit = SubmitField('Change password')


class VerifyEmailForm(FlaskForm):
    email = StringField('Email', filters=[_strip], validators=[DataRequired(), Email()])
    verification_code = StringField('Verification Code', filters=[_digits_only], validators=[DataRequired(), Length(min=6, max=6)])
    submit = SubmitField('Verify Account')


class ReviewForm(FlaskForm):
    rating = StringField('Rating', validators=[DataRequired()]) # Consider using SelectField for 1-5 stars
    comment = TextAreaField('Comment', validators=[Optional(), Length(max=500)])
    submit = SubmitField('Submit Review')


class UpdateCartForm(FlaskForm): # For updating quantity in cart
    quantity = StringField('Quantity', validators=[DataRequired()]) # Should be IntegerField from wtforms.fields.html5
    submit = SubmitField('Update')


class ProductForm(FlaskForm):
    name = StringField('Product name', validators=[DataRequired(), Length(max=100)])
    price = FloatField('Price (KSh)', validators=[DataRequired(), NumberRange(min=0.01)]) # This is the actual price
    original_price = FloatField('Was price (optional)',
    validators=[Optional(), NumberRange(min=0)])
    description = TextAreaField('Description', validators=[Optional(), Length(max=1000)]) # Changed from StringField with widget
    category = SelectField('Category', choices=PRODUCT_CATEGORY_CHOICES, validators=[DataRequired()])
    stock = IntegerField('In stock', validators=[InputRequired(message='Enter the stock (0 if sold out).'), NumberRange(min=0)]) # Changed from StringField
    image = FileField('Product Image', validators=[Optional(), FileAllowed(['jpg', 'png', 'jpeg', 'gif', 'webp'])])
    status = SelectField('Status', choices=list(PRODUCT_STATUS_LABELS.items()), default='active')
    submit = SubmitField('Save Product')


class AdminUserForm(FlaskForm): # For Admin Add/Edit User
    username = StringField('Username', validators=[DataRequired(), Length(min=4, max=25),
        Regexp(r'^[A-Za-z0-9._-]+$', message='Use only letters, numbers, dots, dashes and underscores.')])
    email = StringField('Email', validators=[DataRequired(), Email()])
    password = PasswordField('Password (leave blank to keep current)', validators=[Optional(), Length(min=8, message="Use at least 8 characters.")])
    confirm_password = PasswordField('Confirm Password', validators=[EqualTo('password')])
    role = SelectField('Admin access', default='', choices=[('', 'None: a customer')] + [
        (r, f'{ROLE_LABELS[r]}: {ROLE_HELP[r]}') for r in ROLES])
    confirmed = BooleanField('Email Confirmed?') # Allow admin to manually confirm
    submit = SubmitField('Save User')


class AdminResetPasswordForm(FlaskForm):
    new_password = PasswordField('New Password', validators=[DataRequired(), Length(min=8, message="Use at least 8 characters.")])
    confirm_password = PasswordField('Confirm New Password', validators=[DataRequired(), EqualTo('new_password')])
    submit = SubmitField('Reset Password')


KENYAN_PHONE_RE = r'^(?:\+?254|0)[17]\d{8}$'


_strip_spaces = lambda v: v.replace(' ', '').replace('-', '') if v else v


class CheckoutForm(FlaskForm):
    contact_name = StringField('Full name', validators=[DataRequired(message='Please enter the name of the person receiving the order.'), Length(max=80)])
    contact_phone = StringField('Phone number', filters=[_strip_spaces], validators=[
        DataRequired(message='We need a phone number to reach you about your order.'),
        Regexp(KENYAN_PHONE_RE, message='Enter a Kenyan number like 0712345678 or +254712345678.')])
    delivery_zone = StringField('Delivery option', validators=[DataRequired(message='Please choose delivery or pickup.')])
    shipping_address = TextAreaField('Delivery address', validators=[Optional(), Length(max=300)])
    landmark = StringField('Landmark / directions', validators=[Optional(), Length(max=200)])
    location = StringField('Location', validators=[Optional(), Length(max=40)])   # "lat,lng" from the phone's GPS (optional)
    # Tuma kwa Mama: send the order to someone else
    is_gift = BooleanField('Send to someone else')
    recipient_name = StringField("Recipient's name", validators=[Optional(), Length(max=80)])
    recipient_phone = StringField("Recipient's phone", filters=[_strip_spaces], validators=[
        Optional(), Regexp(KENYAN_PHONE_RE, message='Enter a Kenyan number like 0712345678 or +254712345678.')])
    gift_message = StringField('Message (optional)', validators=[Optional(), Length(max=160)])
    payment_method = StringField('Payment Method', validators=[DataRequired(message='Please choose how you will pay.')])
    # For M-Pesa (defaults to the contact phone when left empty)
    phone_number = StringField('M-Pesa Phone Number', filters=[_strip_spaces], validators=[
        Optional(),
        Regexp(r'^(?:\+?254|0)[17]\d{8}$', message='Enter a Safaricom number like 0712345678 or +254712345678.')
    ])
    promo_code = StringField('Promo code', validators=[Optional(), Length(max=40)])
    # Saved addresses: "Save this address as [Home]" (saved after the order is placed)
    save_address = BooleanField('Save this address as')
    save_label = StringField('Address name', validators=[Optional(), Length(max=30)])
    submit = SubmitField('Place Order')


class AddressForm(FlaskForm):
    """A saved delivery address (Home, Office, Mum's place) at /account/addresses."""
    label = StringField('Name this address', validators=[DataRequired(message='Give the address a name, e.g. Home or Office.'), Length(max=30)])
    contact_name = StringField('Who receives the order', validators=[DataRequired(message='Enter the name of the person receiving the order.'), Length(max=80)])
    contact_phone = StringField('Their phone number', filters=[_strip_spaces], validators=[
        DataRequired(message='We need a phone number for the rider to call.'),
        Regexp(KENYAN_PHONE_RE, message='Enter a Kenyan number like 0712345678 or +254712345678.')])
    delivery_zone = SelectField('Delivery area', choices=[], validators=[DataRequired(message='Choose a delivery area.')])
    address = TextAreaField('Delivery address', validators=[DataRequired(message='Enter the delivery address (street, building, town).'),
                                                            Length(min=5, max=300, message='Enter the delivery address (street, building, town).')])
    landmark = StringField('Landmark / directions', validators=[Optional(), Length(max=200)])
    location = StringField('Location', validators=[Optional(), Length(max=40)])
    is_gift = BooleanField("This is someone else's address (for gift orders)")
    submit = SubmitField('Save address')


class ShopSettingsForm(FlaskForm):
    submit = SubmitField('Save settings')


class DeliveryZoneForm(FlaskForm):
    name = StringField('Name', validators=[DataRequired(), Length(max=80)])
    kind = SelectField('Type', choices=[('delivery', 'Delivery area'), ('pickup', 'Pickup point')])
    fee = FloatField('Fee (KSh)', default=0, validators=[Optional(), NumberRange(min=0)])
    free_over = FloatField('Free when the order reaches (KSh, optional)', validators=[Optional(), NumberRange(min=0)])
    eta = StringField('Delivery time (e.g. Same day, 1-2 days)', validators=[Optional(), Length(max=60)])
    details = TextAreaField('Areas covered, or pickup address and opening hours', validators=[Optional(), Length(max=300)])
    sort_order = IntegerField('Order in list (0 is first)', default=0, validators=[Optional(), NumberRange(min=0)])
    is_active = BooleanField('Show at checkout', default=True)
    submit = SubmitField('Save')


class PromotionForm(FlaskForm):
    title = StringField('Title', validators=[DataRequired(), Length(max=100)])
    image = FileField('Banner image', 
                      validators=[Optional(), 
                                  FileAllowed(['jpg', 'png', 'jpeg', 'gif', 'webp'], 'Images only!')])
    target_url = StringField('Link (e.g. /?category=Electronics or /product/12)',
                             validators=[Optional(), Length(max=255),
                                         Regexp(r'^(/(?!/)\S*|https?://\S+)$', message='Use a link that starts with / (a page on this shop) or https://')])
    alt_text = StringField('Describe the image (for screen readers)', 
                           validators=[Optional(), Length(max=150)])
    
    original_price = FloatField('Old price, for your records (never shown)', 
                                validators=[Optional(), NumberRange(min=0)])
    promo_price = FloatField('Price shown on the banner (optional)', 
                             validators=[Optional(), NumberRange(min=0)])
    discount_text = StringField('Label on the banner (optional)', 
                                validators=[Optional(), Length(max=50)])
    
    is_active = BooleanField('Show on the home page', default=True)
    display_order = IntegerField('Position (0 = first)', default=0, 
                                 validators=[Optional(), NumberRange(min=0)])
    starts_at = StringField('Show from (optional)', validators=[Optional(), Length(max=20)])   # Nairobi time
    ends_at = StringField('Hide after (optional)', validators=[Optional(), Length(max=20)])
    submit = SubmitField('Save Promotion')


class PromoCodeForm(FlaskForm):
    code = StringField('Code', filters=[lambda v: re.sub(r'\s+', '', v or '').upper()], validators=[
        DataRequired(message='Enter a code, e.g. KARIBU10.'),
        Regexp(r'^[A-Z0-9][A-Z0-9_-]{2,29}$', message='Use 3-30 letters, numbers, - or _ (no spaces), e.g. KARIBU10.')])
    kind = SelectField('Type', choices=[('percent', 'Percent off'), ('amount', 'Amount off (KSh)'), ('free_delivery', 'Free delivery')])
    value = FloatField('Discount', validators=[Optional(), NumberRange(min=0)])
    max_discount = FloatField('Most it can take off (KSh)', validators=[Optional(), NumberRange(min=1)])
    min_order = FloatField('Minimum spend (KSh)', validators=[Optional(), NumberRange(min=0)])
    max_uses = IntegerField('Total uses allowed', validators=[Optional(), NumberRange(min=1)])
    per_customer = IntegerField('Uses per customer', default=1, validators=[Optional(), NumberRange(min=1, max=100)])
    first_order_only = BooleanField('First order only (new customers)')
    starts_at = StringField('Starts', validators=[Optional(), Length(max=20)])
    ends_at = StringField('Ends', validators=[Optional(), Length(max=20)])
    note = StringField('Note for staff', validators=[Optional(), Length(max=120)])
    is_active = BooleanField('Switched on', default=True)
    submit = SubmitField('Save')

    def validate(self, extra_validators=None):
        ok = super().validate(extra_validators)
        if self.kind.data == 'percent' and not (self.value.data and 0 < self.value.data <= 90):
            self.value.errors.append('Enter a percent between 1 and 90.')
            ok = False
        if self.kind.data == 'amount' and not (self.value.data and self.value.data > 0):
            self.value.errors.append('Enter how many shillings to take off.')
            ok = False
        return ok
