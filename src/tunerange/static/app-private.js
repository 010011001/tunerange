/* Enabled only after private upload safeguards pass the launch gate. */
(() => {
  "use strict";
  const byId = id => document.getElementById(id);
  const fileInput=byId('import-audio'), drop=byId('import-drop'), button=byId('import-check'), status=byId('import-status'), rights=byId('media-rights');
  const fileTab=byId('import-file-tab'), urlTab=byId('import-youtube-tab'), urlInput=byId('import-youtube-url');
  if(!fileInput || !rights || !fileTab || !urlTab || !urlInput) return;
  const filePanel=byId('import-file-panel'), urlPanel=byId('import-youtube-panel');
  const icons='<svg viewBox="0 0 24 24" aria-hidden="true"><path d="m5 12 5 5 9-10"/></svg>';
  const HIGH_VOLUME="There's a high volume of requests at the moment. Please wait — your request is in the queue and will start automatically.";
  let file=null, mode='file';
  function show(message,error=false){status.hidden=false;status.textContent=message;status.dataset.error=String(error);}
  function clear(){status.hidden=true;status.textContent='';status.dataset.error='false';}
  async function api(path,options={}){
    const r=await fetch(path,{cache:'no-store',credentials:'same-origin',...options});
    if(r.status===401){location.replace('/');throw new Error('Please sign in again.');}
    const data=await r.json();if(!r.ok)throw new Error(data.detail || 'Request failed.');return data;
  }
  const wait=ms=>new Promise(resolve=>setTimeout(resolve,ms));
  async function poll(task,alive=()=>true,onStatus=()=>{}){
    while(task.status==='reserved'||task.status==='queued'||task.status==='running'){
      if(!alive())return null;onStatus(task.status,task.message,task.queue_position);await wait(1500);
      if(!alive())return null;task=await api('/api/private/tasks/'+task.id);
    }
    if(task.status==='failed')throw new Error(task.error||'Processing failed. No quota charged.');return task;
  }
  async function refreshUsage(){
    const target=byId('private-usage');if(!target)return;
    try{const u=await api('/api/private/usage');target.textContent=`Today: ${u.imports_used}/${u.imports_limit} imports · ${u.renders_used}/${u.renders_limit} new keys · ${u.active_jobs?'Processing active':'Ready'}`;}
    catch(_){target.textContent='Could not load current limits.';}
  }
  function select(files){
    file=null;
    byId('import-file-name').textContent='Choose or drop an audio file';
    byId('import-file-detail').textContent='MP3, WAV, M4A or FLAC · up to 50 MB';
    if(files.length!==1 || !/\.(mp3|wav|m4a|flac)$/i.test(files[0].name)||files[0].size===0||files[0].size>50*1024*1024){show('Choose one supported audio file up to 50 MB.',true);return;}
    file=files[0];byId('import-file-name').textContent=file.name;byId('import-file-detail').textContent=(file.size/1024/1024).toFixed(1)+' MB';show('File selected. Confirm permission before uploading.');
  }
  function switchTo(next){
    mode=next;
    fileTab.setAttribute('aria-pressed',String(next==='file'));
    urlTab.setAttribute('aria-pressed',String(next==='youtube'));
    filePanel.hidden=next!=='file';
    urlPanel.hidden=next!=='youtube';
    button.innerHTML=(next==='file'?'Upload and process':'Process link')+' '+icons;
    clear();
  }
  function checkLink(value){
    let link;
    try{link=new URL(value.trim());}catch(_){return 'Paste a valid HTTPS YouTube video link.';}
    const host=link.hostname.toLowerCase();
    if(link.protocol!=='https:'||link.username||link.password||link.port||
       !['youtube.com','www.youtube.com','m.youtube.com','music.youtube.com','youtu.be'].includes(host))return 'Use an HTTPS link from YouTube or youtu.be.';
    if(link.pathname==='/playlist')return "Playlists aren't supported. Copy a standalone link to one song.";
    let id;
    if(host==='youtu.be')id=/^\/([\w-]{11})\/?$/.exec(link.pathname)?.[1];
    else if(link.pathname==='/watch'&&link.searchParams.getAll('v').length===1)id=link.searchParams.get('v');
    else if(link.pathname.startsWith('/shorts/'))id=/^\/shorts\/([\w-]{11})\/?$/.exec(link.pathname)?.[1];
    else if(link.pathname.startsWith('/live/'))return "Live stream links aren't supported. Choose a recorded song.";
    if(!id||!/^[A-Za-z0-9_-]{11}$/.test(id))return 'Choose a single standard YouTube video link.';
    return null;
  }
  async function ready(task){
    if(!task||task.status!=='done')return;
    show('Your private song is ready.');
    file=null;rights.checked=false;fileInput.value='';
    byId('import-file-name').textContent='Choose or drop an audio file';
    byId('import-file-detail').textContent='MP3, WAV, M4A or FLAC · up to 50 MB';
    window.dispatchEvent(new Event('singerist-library-updated'));
    if(task.song_id&&window.openSongById)window.openSongById(task.song_id);
  }
  document.querySelector('.import-primary').addEventListener('click',()=>{byId('song-import').scrollIntoView({block:'start'});(mode==='file'?fileTab:urlTab).focus({preventScroll:true});});
  fileTab.addEventListener('click',()=>switchTo('file'));
  urlTab.addEventListener('click',()=>switchTo('youtube'));
  drop.addEventListener('click',()=>fileInput.click());fileInput.addEventListener('change',()=>{if(fileInput.files.length)select(fileInput.files);fileInput.value='';});
  drop.addEventListener('dragover',e=>{e.preventDefault();drop.classList.add('is-dragging');});drop.addEventListener('dragleave',()=>drop.classList.remove('is-dragging'));drop.addEventListener('drop',e=>{e.preventDefault();drop.classList.remove('is-dragging');select(e.dataTransfer.files);});
  urlInput.addEventListener('input',clear);
  urlInput.addEventListener('keydown',e=>{if(e.key==='Enter'){e.preventDefault();button.click();}});
  button.addEventListener('click',async()=>{
    if(mode==='file'){
      if(!file)return show('Choose an audio file first.',true);
      if(!rights.checked)return show('Please confirm you have permission to process this audio.',true);
      button.disabled=true;drop.disabled=true;show('Uploading audio…');
      try{
        const task=await api('/api/private/imports',{method:'POST',headers:{'Content-Type':'application/octet-stream','X-File-Name':encodeURIComponent(file.name),'X-Request-Id':crypto.randomUUID(),'X-Media-Rights':'confirmed'},body:file});
        const done=await poll(task,()=>true,(s,message)=>show(s==='queued'?(message||HIGH_VOLUME):s==='reserved'?'Uploading audio…':'Analyzing audio…'));
        await ready(done);
      }catch(e){show(e.message,true);}finally{button.disabled=false;drop.disabled=false;refreshUsage();}
      return;
    }
    const linkError=checkLink(urlInput.value);
    if(linkError)return show(linkError,true);
    if(!rights.checked)return show('Please confirm you have permission to process this audio.',true);
    button.disabled=true;show('Queuing YouTube link…');
    try{
      const task=await api('/api/private/urls',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({url:urlInput.value.trim(),request_id:crypto.randomUUID(),rights:true})});
      const done=await poll(task,()=>true,(s,message)=>show(s==='queued'?(message||HIGH_VOLUME):'Downloading and analyzing your song…'));
      await ready(done);
    }catch(e){show(e.message,true);}finally{button.disabled=false;refreshUsage();}
  });
  window.preparePrivateAudio=async(songId,semitones,alive,vocals,onStatus)=>{
    const task=await api('/api/private/renders',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({song_id:songId,semitones,vocals:vocals==='off'?'off':'on',request_id:crypto.randomUUID()})});
    const result=await poll(task,alive,onStatus);refreshUsage();return result;
  };
  window.deletePrivateSong=async(songId,title)=>{
    if(!window.confirm('Delete your private song and cached transpositions: '+title+'?'))return false;
    try{await api('/api/private/songs/'+songId+'/delete',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});show('Song removed. Storage cleanup is queued.');refreshUsage();return true;}catch(e){show(e.message,true);return false;}
  };
  // A reloaded tab can recover the current job without exposing another account’s queue.
  api('/api/private/tasks').then(async data=>{
    const active=data.tasks.find(t=>t.status==='queued'||t.status==='running');
    if(active){button.disabled=true;drop.disabled=true;try{await ready(await poll(active,()=>true,(s,message)=>show(s==='queued'?(message||HIGH_VOLUME):'Processing your song…')));}catch(e){show(e.message,true);}finally{button.disabled=false;drop.disabled=false;refreshUsage();}}
  }).catch(()=>{});
  refreshUsage();
})();
