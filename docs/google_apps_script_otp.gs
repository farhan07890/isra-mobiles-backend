/**
 * Google Apps Script Web App for ISRA MOBILES Free Email OTP Delivery (100 emails/day free on @gmail.com)
 *
 * Setup (2 minutes, no credit card):
 * 1. Open https://script.google.com while signed into your store's Gmail account.
 * 2. Create a New Project, paste this entire script, and replace CHANGE_THIS_TO_YOUR_LONG_RANDOM_SECRET below.
 * 3. Click Deploy -> New deployment -> Type: Web app
 *    - Execute as: Me (your store Gmail)
 *    - Who has access: Anyone
 * 4. Authorize Gmail access when Google prompts ("Review permissions" -> Advanced -> Go to project -> Allow).
 * 5. Copy the Web app URL (ends in /exec) into Render Env:
 *      GOOGLE_APPS_SCRIPT_OTP_URL=https://script.google.com/macros/s/.../exec
 *      GOOGLE_APPS_SCRIPT_OTP_SECRET=<same secret you set below>
 */

const SHARED_SECRET = 'CHANGE_THIS_TO_YOUR_LONG_RANDOM_SECRET';

function doPost(e) {
  try {
    if (!e || !e.postData || !e.postData.contents) {
      return jsonResponse({ status: 'error', message: 'Empty payload' });
    }

    const data = JSON.parse(e.postData.contents);
    if (!data.secret || data.secret !== SHARED_SECRET) {
      return jsonResponse({ status: 'error', message: 'Unauthorized' });
    }

    const recipient = String(data.to || '').trim();
    if (!recipient || recipient.indexOf('@') === -1) {
      return jsonResponse({ status: 'error', message: 'Invalid recipient email' });
    }

    const remaining = MailApp.getRemainingDailyQuota();
    if (remaining <= 0) {
      return jsonResponse({ status: 'error', message: 'Daily Gmail quota exhausted' });
    }

    const subject = String(data.subject || 'ISRA MOBILES Verification Code');
    const textBody = String(data.text || ('Your verification code is: ' + (data.otp || '')));
    const options = {};
    if (data.html) {
      options.htmlBody = String(data.html);
    }
    options.name = 'ISRA MOBILES';

    MailApp.sendEmail(recipient, subject, textBody, options);
    return jsonResponse({ status: 'success', remaining_quota: remaining - 1 });
  } catch (err) {
    return jsonResponse({ status: 'error', message: err ? err.toString() : 'Send failed' });
  }
}

function jsonResponse(obj) {
  return ContentService
    .createTextOutput(JSON.stringify(obj))
    .setMimeType(ContentService.MimeType.JSON);
}
