const fs=require('fs');
const html=fs.readFileSync(__dirname+'/teacher.html','utf8');
const core=html.split('No DOM, no fetch, no randomness. Deterministic throughout. */')[1].split('/* ================= /CORE')[0];
eval(core);
let pass=0,fail=0; const t=(n,c)=>{c?pass++:(fail++,console.log('FAIL',n))};
// rejection hold
let g=new TeacherGate();
t('initial invitation',g.canFetch(false).ok);
g.continuationDelivered();
t('one per invitation: no refetch without user words',!g.canFetch(false).ok && g.canFetch(false).reason==='no-invitation');
g.userWrote(5); t('user words re-invite',g.canFetch(false).ok);
g.rejected();
t('rejection holds',!g.canFetch(false).ok && g.canFetch(false).need===40);
g.userWrote(39); t('39 new chars still holds',!g.canFetch(false).ok && g.canFetch(false).need===1);
t('40th lifts',g.userWrote(1)==='hold-lifted' && g.canFetch(false).ok);
g.rejected(); g.userWrote(10); g.explicitAsk();
t('Ask overrides hold',g.canFetch(false).ok);
g.rejected(); t('force overrides in canFetch',g.canFetch(true).ok);
// deriveState truthfulness
const base={teacherOn:true,fetching:false,dripping:false,hold:false,holdNeed:40,bufferHeld:false,focused:true,error:null,hasKey:true,docShort:false,silenceMs:68200,pauseNeededMs:525,invitation:true};
t('long pause not "you are writing"',deriveState(base).title!=='YOU ARE WRITING');
t('long pause + invitation',deriveState(base).title==='PAUSED — TEACHER MAY SPEAK');
t('long pause no invitation waits',deriveState({...base,invitation:false}).title==='WAITING FOR YOU');
t('focus loss + buffer held',deriveState({...base,bufferHeld:true,focused:false}).title==='PAUSED — KEYBOARD NOT CONNECTED');
t('hold shows need',deriveState({...base,hold:true,holdNeed:17}).detail.includes('17'));
t('error shown when buffer empty paused',deriveState({...base,error:'HTTP 402'}).title==='TEACHER UNREACHABLE');
t('typing state only when recent key',deriveState({...base,silenceMs:100}).title==='YOU ARE WRITING');
t('fetching wins',deriveState({...base,fetching:true}).mode==='fetching');
// existing principles
let d=new WeDocument(); d.appendUser('a'); d.appendMachine('b');
t('merge',d.mergeLastMachineChar()==='b'&&d.text()==='ab'&&d.counts().user===2);
let tp=new TempoProfile(null); tp.observe('a','b',100); tp.observe('a','b',120);
t('tempo digraph',tp.intervalFor('a','b')===110);
t('double space',applyDoubleSpace('end.','Next',0.9)==='  Next');
t('no logprobs honest',parseCompletion({choices:[{message:{content:'hi'}}]}).hasLogprobs===false);
t('gate stops below threshold',gateTokens([{text:'ok',prob:.9},{text:'no',prob:.1}],.5).chars.length===2);
t('no Math.random in file',!html.includes('Math.random'));
t('no auto-refetch on spent',!html.includes('continuation delivered — your pause will ask for more'));
// fetch error naming: HTTP vs parse vs network are distinct
t('401 named with key hint',describeFetchError({status:401,body:'{"error":"authentication required"}'},'https://crousia.com/v1/chat/completions').includes('HTTP 401')&&describeFetchError({status:401},'x').includes('API key does not match'));
t('parse failure named',describeFetchError({kind:'parse',status:200,body:'<html>'},'https://x/v1').includes('not JSON'));
t('network failure names endpoint',describeFetchError({kind:'network',message:'Load failed'},'https://crousia.com/v1/chat/completions').includes('no answer from https://crousia.com/v1/chat/completions'));
t('no logprobs retry on 401',html.includes('err.status === 400 || err.status === 422'));
// crousia preset: small asks for a slow honest model
t('crousia preset exists',html.includes('value="crousia"')&&html.includes('https://crousia.com/v1/chat/completions')&&html.includes('LFM2.5-1.2B-Instruct-Q4_K_M'));
t('crousia small params',html.includes('maxTokens: 80, contextChars: 1200, topLogprobs: 3'));
t('gemini params unchanged',/gemini:[\s\S]{0,300}maxTokens: 220, contextChars: 4000, topLogprobs: 5/.test(html));
t('request uses preset params',html.includes('max_tokens: params.maxTokens')&&html.includes('body.top_logprobs = params.topLogprobs')&&html.includes('presetParams().contextChars'));
t('timeout named distinctly',describeFetchError({kind:'timeout',message:'timed out after 60s'},'https://crousia.com/v1/chat/completions').includes('timed out waiting for'));
t('crousia needs no key',html.includes('keyRequired: false')&&html.includes('PRESETS[settings.preset].keyRequired !== false'));
t('auth header only when key present',html.includes('if (settings.apiKey.trim())'));
t('no web-password hint',!html.includes('API key = your web password'));
console.log(pass+'/'+(pass+fail)+' pass'); process.exit(fail?1:0);
