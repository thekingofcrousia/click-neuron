// Gate tests for mysterious.html — extracts the pure functions and
// feeds mocked completion_probabilities, including the exact live
// distribution that silenced the page (space 39%, newline 20%,
// "What" 8% at the seam after a complete sentence).
const fs = require('fs');
const html = fs.readFileSync(__dirname + '/mysterious.html', 'utf8');
const src = html.slice(html.indexOf('function stripEcho'),
                       html.indexOf('function ask()'));
eval(src);

let pass = 0, fail = 0;
function check(name, got, want) {
  if (got === want) { pass++; console.log('ok   ' + name); }
  else { fail++; console.log('FAIL ' + name + '\n  got:  ' +
    JSON.stringify(got) + '\n  want: ' + JSON.stringify(want)); }
}
const T = (token, p) => ({ token, logprob: Math.log(p) });
const J = toks => ({ completion_probabilities: toks });

// The live seam: uncertain whitespace + uncertain first word, then a
// sentence the model knows. Must write.
check('live seam writes',
  gatedContinuation(J([
    T(' ', .39), T('\n\n', .20), T('What', .08), T("'s", .85),
    T(' up', .60), T('?', .90), T(' The', .55), T(' page', .70),
    T(' waits', .45), T('.', .80)]),
    'Hello there? I am trying to type something interesting.'),
  " \n\nWhat's up? The page waits.");

// Whitespace alone is silence, not stray newlines.
check('whitespace only is silent',
  gatedContinuation(J([T('\n\n', .20), T(' ', .39)]), 'Done.'), '');

// No evidence to start: first-window average under 25% -> silence,
// and pending seam whitespace is not emitted either.
check('low window average is silent',
  gatedContinuation(J([
    T(' ', .39), T('Maybe', .10), T(' the', .20), T(' thing', .15),
    T(' is', .30), T(' here', .20), T('.', .90)]), 'Done.'),
  '');

// After the window, a token under the 10% floor stops writing
// before it — it truly doesn't know there.
check('floor stops after window',
  gatedContinuation(J([
    T(' The', .80), T(' road', .70), T(' goes', .65), T(' on', .75),
    T(' past', .60), T(' xylophone', .05), T(' fields', .80)]),
    'We walked.'),
  ' The road goes on past');

// A sampling freak under 2% is never emitted, even in the window.
check('hard floor inside window',
  gatedContinuation(J([
    T(' The', .80), T(' zqx', .01), T(' road', .70), T(' goes', .65),
    T(' on', .75), T('.', .80)]), 'We walked.'),
  ' The');

// Uncertain-but-not-lost mid-sentence (15%) continues.
check('mid uncertainty continues',
  gatedContinuation(J([
    T(' The', .80), T(' road', .70), T(' goes', .65), T(' on', .75),
    T(' past', .60), T(' the', .15), T(' river', .70), T('.', .85)]),
    'We walked.'),
  ' The road goes on past the river.');

// Assistant drift is cut; the document ends where the assistant begins.
check('assistant drift cut',
  gatedContinuation(J([
    T(' Hello', .70), T(' there', .80), T('.', .75),
    T(" I'm a language model", .90), T(' and', .80)]), 'Hi.'),
  ' Hello there.');

// Echo of the writer's tail is stripped, continuation kept.
check('echo stripped',
  gatedContinuation(J([
    T('something interesting', .90), T(', but', .60),
    T(' we', .70), T(' know', .65), T('.', .80)]),
    'I am trying to type something interesting'),
  ', but we know.');

// Writer already left a trailing space: don't double it.
check('no doubled space',
  gatedContinuation(J([
    T(' ', .39), T('Then', .60), T(' we', .70), T(' went', .65),
    T(' home', .75), T('.', .85)]), 'We walked. '),
  'Then we went home.');

// Blank-line runs cap at one paragraph break.
check('blank lines capped',
  gatedContinuation(J([
    T('\n\n\n\n', .30), T('Then', .60), T(' we', .70), T(' went', .65),
    T(' home', .75), T('.', .85)]), 'We walked.'),
  '\n\nThen we went home.');

console.log(`\n${pass}/${pass + fail} passed`);
process.exit(fail ? 1 : 0);
