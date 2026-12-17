let accountCache=null,selectedAccounts=new Set();
function esc(value){return value.replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;').replaceAll('"','&quot;').replaceAll("'",'&#39;')}
function toggleAccount(input){if(input.checked)selectedAccounts.add(input.value);else selectedAccounts.delete(input.value)}
function filterAccounts(){let box=document.querySelector('#accounts'),q=document.querySelector('#account-q').value.trim().toLowerCase();if(!accountCache){box.textContent='Список ещё не загружен';return}let found=accountCache.filter(a=>a.toLowerCase().includes(q)),shown=found.slice(0,2000);box.innerHTML=shown.map(a=>`<label><input type="checkbox" value="${esc(a)}" ${selectedAccounts.has(a)?'checked':''} onchange="toggleAccount(this)"> ${esc(a)}</label>`).join('')||'Ничего не найдено';document.querySelector('#account-count').textContent=`Показано: ${shown.length} из ${found.length}; загружено с Zimbra: ${accountCache.length}`}
async function loadAccounts(force=false){let d=document.querySelector('#accounts-dialog');if(!d)return;if(!d.open)d.showModal();if(accountCache&&!force){filterAccounts();return}let box=document.querySelector('#accounts');box.textContent='Загрузка с Zimbra…';try{let r=await fetch('/api/accounts'),x=await r.json();if(!r.ok)throw Error(x.detail);accountCache=x.accounts;filterAccounts()}catch(e){box.textContent='Ошибка: '+e.message}}
async function enqueue(){let accounts=[...selectedAccounts];if(!accounts.length)return;let r=await fetch('/api/jobs',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({accounts})});if(r.ok)location.reload();else alert((await r.json()).detail)}
async function act(id,action){if(action==='delete'&&!confirm('Удалить задачу и связанные файлы?'))return;let r=await fetch(`/api/jobs/${id}/${action}`,{method:'POST'});if(r.ok)location.reload();else alert('Операция не выполнена')}
function transferInfo(j, done, total) {
    const details = [];
    if (j.status === 'DOWNLOADING') {
        if (done != null) details.push(fmt(done));
        if (j.rate > 0) {
            details.push(fmt(j.rate)+'/с');
            if (total > done) details.push('осталось ≈ '+Math.ceil((total-done)/j.rate/60)+' мин');
        }
    }
    if (j.activity) {
        const when = new Date(j.activity);
        details.push(when.toLocaleString('ru-RU'));
        if (j.status === 'DOWNLOADING' && Date.now()-when.getTime()>180000)
            details.push('нет обновлений более 3 мин');
    }
    return details.join(' · ');
}
async function refreshJobs(){let q=encodeURIComponent(document.querySelector('#job-search').value);let r=await fetch('/api/jobs?q='+q),jobs=await r.json(),body=document.querySelector('#jobs');body.innerHTML=jobs.map(j=>`<tr><td>#${j.id}<br><b>${esc(j.account)}</b></td><td><span class="badge ${j.status}">${j.status}</span>${j.error?`<small class="error-text">${esc(j.error)}</small>`:''}</td><td><progress value="${j.progress}" max="100"></progress> ${j.progress}%<br><small>${esc(transferInfo(j,j.transferred,j.tgz_bytes))}</small></td><td>${fmt(j.mailbox_bytes)} / ${fmt(j.tgz_bytes)} / ${fmt(j.pst_bytes)}</td><td>${j.message_count??'—'}</td><td class="actions">${j.status==='COMPLETED'?`<a class="button" href="/jobs/${j.id}/download">Скачать</a>`:''}<button onclick="act(${j.id},'retry')">Повторить</button><button onclick="act(${j.id},'cancel')">Отменить</button><button class="danger" onclick="act(${j.id},'delete')">Удалить</button></td></tr>`).join('')}
function fmt(n){if(n==null)return'—';for(let u of ['Б','КБ','МБ','ГБ','ТБ']){if(n<1024)return n.toFixed(n<10&&u!=='Б'?1:0)+' '+u;n/=1024}return n.toFixed(1)+' ПБ'}
if(document.querySelector('#jobs')) { refreshJobs(); setInterval(refreshJobs,5000); }
