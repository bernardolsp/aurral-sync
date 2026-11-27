// Chrome's File System Access API operates on a user-selected mounted volume.
class BrowserDisc {
 static async open(root, user, server) {
  const disc = new BrowserDisc();
  Object.assign(disc, {root, user, server, job:{}, busy:false, plan:null});
  disc.sql = await initSqlJs({locateFile: name => '/vendor/sql.js/'+name});
  disc.manifestPath = '.disc-sync/'+(await disc.hash(server+'\n'+user)).slice(0,16)+'.sqlite';
  disc.records = Object.create(null);
  const snapshot = await disc.file(disc.manifestPath);
  if(snapshot){
   const db = new disc.sql.Database(new Uint8Array(await snapshot.arrayBuffer()));
   try{
    for(const [key,value] of db.exec('SELECT key,data FROM manifest')[0].values)
     disc.records[key]=JSON.parse(value);
   }finally{db.close()}
   const identity=disc.records.identity;
   if(identity?.[0]!==1||identity[2]!==user||identity[3]!==server)throw Error('This manifest belongs to another Aurral connection.');
  }else{
   disc.records.identity=[1,'browser-'+crypto.randomUUID(),user,server,''];
  }
  disc.diskRevision=disc.records.identity[4];
  disc.id='local:'+disc.records.identity[1];
  for(const key of ['files','source_hashes','members'])disc.records[key]??=Object.create(null);
  await disc.checkKnown();
  return disc;
 }
 async hash(value){
  const bytes=typeof value==='string'?new TextEncoder().encode(value):value;
  return Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256',bytes)),b=>b.toString(16).padStart(2,'0')).join('');
 }
 async directory(path,create=false){
  let dir=this.root;
  for(const part of path?path.split('/'):[]){
   if(!part||part==='.'||part==='..'||part.includes('\\'))throw Error('Invalid card folder');
   dir=await dir.getDirectoryHandle(part,{create});
  }
  return dir;
 }
 async handle(path,create=false){
  const parts=path.split('/'),name=parts.pop();
  return (await this.directory(parts.join('/'),create)).getFileHandle(name,{create});
 }
 async file(path){
  try{return await (await this.handle(path)).getFile()}
  catch(e){if(e.name==='NotFoundError')return null;throw e}
 }
 async put(path,data){
  const out=await (await this.handle(path,true)).createWritable();
  try{await out.write(data);await out.close()}catch(e){await out.abort().catch(()=>{});throw e}
 }
 async verifyRevision(){
  const snapshot=await this.file(this.manifestPath);
  if(!snapshot&&!this.diskRevision)return;
  if(snapshot){
   const db=new this.sql.Database(new Uint8Array(await snapshot.arrayBuffer()));
   try{
    const value=db.exec("SELECT data FROM manifest WHERE key='identity'")[0]?.values[0][0];
    if(value&&JSON.parse(value)[4]===this.diskRevision)return;
   }finally{db.close()}
  }
  throw Error('This card was updated elsewhere. Disconnect it in the app and select it again.');
 }
 async persist(){
  const db=new this.sql.Database();
  try{
   this.records.identity[4]=crypto.randomUUID();
   db.run('CREATE TABLE manifest(key TEXT PRIMARY KEY,data TEXT NOT NULL)');
   for(const [key,value] of Object.entries(this.records))db.run('INSERT INTO manifest VALUES(?,?)',[key,JSON.stringify(value)]);
   await this.put(this.manifestPath,db.export());
   this.diskRevision=this.records.identity[4];
  }finally{db.close()}
 }
 async checkKnown(){
  const present=new Set();
  for(const [path,stamp] of Object.entries(this.records.files)){
   const file=await this.file(path);
   if(file&&file.size===stamp[0]&&Math.abs(file.lastModified-stamp[1]/1e6)<1)present.add(path);
  }
  this.owned=Object.fromEntries(Object.entries(this.records.members).map(([key,tracks])=>[key,new Set(Object.values(tracks).filter(p=>present.has(p))).size]));
 }
 async entries(path){
  const items=[];
  for await(const h of (await this.directory(path)).values()){
   items.push({name:h.name,folder:h.kind==='directory',size:h.kind==='file'?(await h.getFile()).size:null});
  }
  return items.sort((a,b)=>Number(b.folder)-Number(a.folder)||a.name.localeCompare(b.name));
 }
 async inventory(){
  const files=Object.create(null),old=this.records.files;
  const visit=async(dir,prefix)=>{
   for await(const h of dir.values()){
    if(h.name.startsWith('.')||/[\r\n]/.test(h.name))continue;
    const path=prefix+h.name;
    if(h.kind==='directory'){await visit(h,path+'/');continue}
    if(!/\.(mp3|flac|m4a|aac|ogg|opus|wav|aiff?|ape|dsf|dff|wma|alac)$/i.test(path))continue;
    const f=await h.getFile(),stamp=old[path];
    this.job.title=path;
    const digest=stamp&&stamp[0]===f.size&&Math.abs(f.lastModified-stamp[1]/1e6)<1?stamp[2]:await this.hash(await f.arrayBuffer());
    files[path]=[f.size,f.lastModified*1e6,digest];
   }
  };
  await visit(this.root,'');
  this.records.files=files;
 }
 signature(song){return ['size','suffix','created','changed','duration','bitRate'].map(k=>song[k]??null)}
 async audio(song){
  const response=await fetch('/api/local-audio?'+new URLSearchParams({id:song.id}));
  if(!response.ok)throw Error('Unable to download '+song.title+' ('+response.status+')');
  const chunks=[],reader=response.body.getReader();let length=0;
  for(;;){
   const {done,value}=await reader.read();if(done)break;
   chunks.push(value);length+=value.length;this.job.bytes+=value.length;
  }
  const expected=Number(song.size||response.headers.get('Content-Length'));
  if(!length||(expected&&length!==expected))throw Error('Incomplete download: '+song.title);
  const data=new Blob(chunks),digest=await this.hash(await data.arrayBuffer());
  this.records.source_hashes[song.id]=[this.signature(song),digest];
  return {data,digest};
 }
 async review(keys){
  this.plan=null;
  await this.inventory();
  const files=this.records.files,byHash=new Map(),sizes=new Set();
  for(const [path,[size,,digest]] of Object.entries(files)){byHash.set(digest,path);sizes.add(size)}
  this.job.phase='Checking selections';
  const groups=await api('local-groups',{keys}),rows=new Map();
  for(const group of groups)for(const song of group.songs){
   if(rows.has(song.id))continue;
   this.job.title=song.title;
   const cache=this.records.source_hashes[song.id];
   let digest=cache&&JSON.stringify(cache[0])===JSON.stringify(this.signature(song))?cache[1]:null;
   if(!digest&&byHash.size&&(!song.size||sizes.has(song.size)))digest=(await this.audio(song)).digest;
   rows.set(song.id,{song,path:byHash.get(digest)||null});
  }
  const missing=[...rows.values()].filter(r=>!r.path);
  this.plan={date:new Date().toISOString(),groups:groups.map(({key,name})=>({key,name})),total:rows.size,matched:rows.size-missing.length,copy_bytes:missing.reduce((n,r)=>n+(r.song.size||0),0)};
  this.rows=rows;this.groups=groups;
 }
 clean(value){return String(value||'Unknown').replace(/[<>:"/\\|?*\x00-\x1f]/g,'_').slice(0,45).replace(/^[ .]+|[ .]+$/g,'')||'Unknown'}
 async copy(){
  if(!this.plan)throw Error('Review changes first.');
  await this.verifyRevision();
  this.job.target=this.plan.copy_bytes;this.job.count=this.rows.size;this.job.index=0;
  for(const row of this.rows.values()){
   const song=row.song;this.job.index++;this.job.title=song.title;
   if(row.path){
    const f=await this.file(row.path),stamp=this.records.files[row.path];
    if(!f||f.size!==stamp[0]||Math.abs(f.lastModified-stamp[1]/1e6)>=1)throw Error('Card changed. Review changes again.');
    continue;
   }
   this.job.phase='Downloading from Aurral';
   const {data,digest}=await this.audio(song);
   const ext=String(song.suffix||'').toLowerCase();
   if(!/^[a-z0-9]{1,6}$/.test(ext))throw Error('Unsupported filename extension');
   const path='Music/'+this.clean(song.albumArtist||song.albumArtists?.[0]?.name||song.artist)+'/'+this.clean(song.album)+'/'+this.clean(song.title)+' - '+digest.slice(0,20)+'.'+ext;
   const existing=await this.file(path);
   this.job.phase='Writing to local Disc';
   if(existing){if(await this.hash(await existing.arrayBuffer())!==digest)throw Error('Card file conflict: '+path)}
   else{await this.put(path,data);this.job.written+=data.size}
   const f=await this.file(path);
   this.records.files[path]=[f.size,f.lastModified*1e6,digest];row.path=path;
  }
  for(const group of this.groups){
   const name='DiscSync - '+this.clean(group.name)+' - '+(await this.hash(this.user+group.key)).slice(0,16)+'.m3u';
   const contents='#EXTM3U\n'+group.songs.map(s=>this.rows.get(s.id).path+'\n').join('');
   const digest=await this.hash(contents),existing=await this.file(name);
   const previous=existing&&await this.hash(await existing.arrayBuffer());
   if(existing&&previous!==digest&&previous!==this.records['owned/'+name])throw Error('Playlist was edited on the card: '+name);
   if(previous!==digest)await this.put(name,contents);
   this.records['owned/'+name]=digest;
   this.records.members[group.key]=Object.fromEntries(group.songs.map(s=>[s.id,this.rows.get(s.id).path]));
   for(const s of group.songs)if(s.albumId)(this.records.members['album/'+s.albumId]??={})[s.id]=this.rows.get(s.id).path;
  }
  this.records.last={...this.plan,date:new Date().toISOString(),written:this.job.written};
  await this.persist();await this.checkKnown();this.plan=null;
 }
 async action(op,keys){
  if(this.busy)throw Error('A local transfer is running');
  this.busy=true;this.started=performance.now();
  this.job={action:op,card:this.id,phase:'Reading local card',bytes:0,written:0,seconds:0};
  try{
   if(op==='diff')await this.review(keys);else await this.copy();
   this.job.message=op==='diff'?'Diff ready':'Sync complete';this.job.finished=true;
  }catch(e){this.plan=null;this.job={error:e.message};throw e}
  finally{this.busy=false}
 }
 card(){return {id:this.id,local:true,owned:this.owned,last:this.records.last,plan:this.plan}}
}
