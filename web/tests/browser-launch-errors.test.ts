import assert from 'node:assert/strict'
import test from 'node:test'
import { ApiRequestError, browserLaunchFailure } from '../src/lib/api'
import { translate, type Locale } from '../src/lib/i18n'

const messages = {
  browser_launch_blocked_by_smart_app_control: 'Windows Smart App Control blocked this browser from starting.',
  browser_launch_blocked_by_windows_policy: 'A Windows security policy blocked this browser from starting.',
}

for (const locale of ['en', 'ru', 'zh-CN'] as Locale[]) {
  test(`${locale}: confirmed browser blocks use fixed local messages`, () => {
    for (const [code, message] of Object.entries(messages)) {
      const expected = translate(locale, message)
      assert.equal(browserLaunchFailure(
        new ApiRequestError('private SDK output and command line', 500, code),
        text => translate(locale, text),
      ), expected)
      if (locale !== 'en') assert.notEqual(expected, message)
    }
  })
}

test('unclassified failures keep the usual display path', () => {
  const code = 'browser_launch_blocked_by_smart_app_control'
  for (const error of [
    new ApiRequestError(messages[code], 500, 'internal_error'),
    new ApiRequestError(messages[code], 403, code),
    new Error(messages[code]),
    null,
  ]) assert.equal(browserLaunchFailure(error, text => text), null)
})
