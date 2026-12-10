/* 買った時のデータ（engine.entry_snapshot で残したもの）を表示する。管理画面と検証ページで共通 */
function entryInfoHtml(x){
  if(!x)return '<span class="mut">この取引には、買った時のデータがありません（記録を始める前の取引です）。</span>';
  const E=s=>String(s==null?'':s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
  const N=(v,d=0)=>v==null||isNaN(v)?'—':Number(v).toLocaleString('ja-JP',{minimumFractionDigits:d,maximumFractionDigits:d});
  const P=(v,d=2)=>v==null||isNaN(v)?'—':`<span class="${v>0?'pos':v<0?'neg':''}">${v>0?'+':''}${Number(v).toFixed(d)}%</span>`;
  const T=s=>s?new Date(s).toLocaleTimeString('ja-JP',{timeZone:'Asia/Tokyo',hour:'2-digit',minute:'2-digit',second:'2-digit'}):'—';
  const TR={up:'上向き',down:'下向き',range:'横ばい'};
  const box=(title,body)=>`<div style="border:1px solid var(--line);border-radius:8px;padding:8px 10px;min-width:0;overflow:hidden"><div style="font-weight:700;margin-bottom:4px">${title}</div>${body}</div>`;
  const kv=rows=>'<table style="width:100%;font-size:12.5px">'+rows.filter(r=>r).map(([k,v])=>`<tr><td class="mut" style="text-align:left;white-space:nowrap;padding:1px 8px 1px 0">${k}</td><td style="text-align:left;white-space:normal;overflow-wrap:anywhere">${v}</td></tr>`).join('')+'</table>';
  const out=[];
  out.push(box('買い',kv([['時刻',`${T(x.time)}（合図 ${T(x.signal_time)}）`],['手法',E(x.strategy)],['値段',`合図 ${N(x.signal_price,1)} → 買値 ${N(x.entry,2)}　${N(x.qty)}株`],
    ['損切り',`${N(x.stop,1)}（買値から -${N(x.risk_pct,2)}%）`],x.target!=null&&['利確',`${N(x.target,1)}${x.rr!=null?`（リスクリワード 1:${N(x.rr,1)}）`:''}`],x.note&&['理由',E(x.note)]])));
  if(x.conditions&&x.conditions.length)out.push(box('判定の条件',x.conditions.map(c=>`<div style="font-size:12.5px;white-space:normal;overflow-wrap:anywhere"><span class="${c.ok?'pos':'neg'}">${c.ok?'✓':'✗'}</span> <b>${E(c.label)}</b> <span class="mut">${E(c.text||'')}</span></div>`).join('')));
  const z=x.zone;
  if(z&&z.leg_low!=null)out.push(box('割高・割安ゾーン',kv([['上昇',`${N(z.leg_low,1)} → ${N(z.leg_high,1)}`],['真ん中',N(z.mid,1)],z.dip!=null&&['押しの安値',N(z.dip,1)],z.confirm!=null&&['抜けた戻り高値',N(z.confirm,1)],
    z.pool!=null&&['タッチした内部流動性',N(z.pool,1)],z.fvg&&['タッチしたFVG',`${N(z.fvg[0],1)}〜${N(z.fvg[1],1)}`],z.pos_pct!=null&&['買値の位置',`上昇の下から ${N(z.pos_pct,0)}%（50%より下が割安ゾーン）`]])));
  out.push(box('その銘柄の値動き',kv([['始値・高値・安値',`${N(x.open,1)}・${N(x.high,1)}・${N(x.low,1)}`],['前日比',P(x.change_pct)],['VWAP',`${N(x.vwap,1)}（買値は ${P(x.vwap_diff_pct)}）`],
    ['出来高・売買代金',`${N(x.volume)}株・${x.value?N(x.value/1e8,1)+'億円':'—'}`],['足の平均値幅率',x.range_pct==null?'—':N(x.range_pct,2)+'%'],['当日の値幅',`${x.day_range_pct==null?'—':N(x.day_range_pct,1)+'%'}（1日の平均の ${x.range_used==null?'—':N(x.range_used,0)+'%'}を消化）`],
    ['上位足の向き',x.htf?E(x.htf.split(',').map(z=>{const [m,d]=z.split(':');return `${m==='60'?'1時間':m+'分'}足 ${({up:'↑',down:'↓',range:'→'})[d]||'?'}`}).join('　')):'—'],['1時間足',TR[x.hourly]||'まだ判定できない']])));
  const m=x.market||{},ix=v=>!v?'—':v.available?`${N(v.price,1)}　5分で ${P(v.change)}　寄りから ${P(v.day_change)}`:`<span class="mut">${E(v.reason||'データなし')}</span>`;
  out.push(box('地合い',kv([['判定',`<b>${E(m.level||'—')}</b>${m.halt?' <span class="neg">（新規停止中）</span>':''}`],['日経225先物',ix(m.fut)],['TOPIX',ix(m.topix)],
    ['監視銘柄',m.breadth&&m.breadth.available?`5分前より下げている銘柄 ${N(m.breadth.pct,0)}%（${m.breadth.down}/${m.breadth.total}）`:'<span class="mut">—</span>']])));
  const b=x.board;
  if(b){const mx=Math.max(1,...b.sells.map(r=>r[1]||0),...b.buys.map(r=>r[1]||0));const bar=(q,c)=>`<div style="height:9px;width:${Math.max(1,(q||0)/mx*100)}%;background:${c};opacity:.5;border-radius:2px"></div>`;
    const rows=[...b.sells.slice().reverse().map(r=>`<tr><td style="width:40%">${bar(r[1],'var(--down,#1fa38a)')}</td><td>${N(r[1])}</td><td><b>${N(r[0],1)}</b></td><td></td><td></td></tr>`),
      ...b.buys.map(r=>`<tr><td></td><td></td><td><b>${N(r[0],1)}</b></td><td>${N(r[1])}</td><td style="width:40%">${bar(r[1],'var(--up,#e0525f)')}</td></tr>`)].join('');
    out.push(box(`板（買った時）　<span class="mut" style="font-weight:400">買いの割合 ${b.buy_ratio==null?'—':N(b.buy_ratio,0)+'%'}（売り ${N(b.sell_qty)}／買い ${N(b.buy_qty)}）</span>`,
      `<table style="width:100%;font-size:12px"><tr class="mut"><td>売り</td><td>株数</td><td>値段</td><td>株数</td><td>買い</td></tr>${b.over!=null?`<tr class="mut"><td></td><td>${N(b.over)}</td><td>OVER</td><td></td><td></td></tr>`:''}${rows}${b.under!=null?`<tr class="mut"><td></td><td></td><td>UNDER</td><td>${N(b.under)}</td><td></td></tr>`:''}</table>`))}
  else out.push(box('板（買った時）','<span class="mut">板のデータがありません（板を受信していない銘柄、または検証の再生）</span>'));
  if(x.bars&&x.bars.length)out.push(box('直前の足',`<table style="width:100%;font-size:12px"><tr class="mut"><td>時刻</td><td>始値</td><td>高値</td><td>安値</td><td>終値</td><td>出来高</td></tr>`+
    x.bars.slice().reverse().map(r=>`<tr><td>${T(r[0]).slice(0,5)}</td><td>${N(r[1],1)}</td><td>${N(r[2],1)}</td><td>${N(r[3],1)}</td><td class="${r[4]>r[1]?'pos':r[4]<r[1]?'neg':''}">${N(r[4],1)}</td><td>${N(r[5])}</td></tr>`).join('')+'</table>'));
  let html=`<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:8px;margin-top:6px">${out.join('')}</div>`;
  if(x.company)html+=companyHtml(x.company,'会社のデータ（買った時）');
  return html}
/* 会社のデータ（S3：PER・PBR・配当・時価総額・信用倍率・決算の予定と、最近の適時開示） */
function companyHtml(c,title){
  if(!c)return '';
  const E=s=>String(s==null?'':s).replace(/[&<>"]/g,ch=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[ch]));
  const N=(v,d=0)=>v==null||isNaN(v)?'—':Number(v).toLocaleString('ja-JP',{minimumFractionDigits:d,maximumFractionDigits:d});
  const cap=v=>v==null?'—':v>=1e12?N(v/1e12,2)+'兆円':N(v/1e8,0)+'億円';
  const big=v=>v==null?'—':Math.abs(v)>=1e12?N(v/1e12,2)+'兆円':N(v/1e8,0)+'億円';
  const VC={'有望':'pos','見送り':'neg'};
  const it=(k,v)=>`<span><span class="mut">${k}</span> ${v}</span>`;
  let h=`<div style="border:1px solid var(--line);border-radius:8px;padding:8px 10px;margin-top:8px"><div style="font-weight:700;margin-bottom:4px">${E(title)}　<span style="font-weight:400">${E(c.name||'')}</span> <span class="mut" style="font-weight:400">${E(c.sector||'')}${c.section?'・'+E(c.section):''}${c.price?`　株価 ${N(c.price,1)} で計算`:''}</span></div>`;
  if(c.missing){return h+`<div class="mut">${E(c.missing)}</div></div>`}
  h+='<div style="display:flex;flex-wrap:wrap;gap:4px 22px;font-size:13px">'+[
    it('PER（予想）',`<b>${c.per==null?'—':N(c.per,1)+'倍'}</b>`),it('PBR',`<b>${c.pbr==null?'—':N(c.pbr,2)+'倍'}</b>${c.pbr_note?`<span class="mut">（${E(c.pbr_note)}）</span>`:''}`),
    it('配当利回り（予想）',`<b>${c.div_yield==null?'—':N(c.div_yield,2)+'%'}</b>`),it('時価総額',`<b>${cap(c.cap)}</b>`),
    it('今期の予想純利益',`${big(c.profit_forecast)}${c.profit_growth!=null?`（前期比 <span class="${c.profit_growth>0?'pos':'neg'}">${c.profit_growth>0?'+':''}${N(c.profit_growth,1)}%</span>）`:''}`),
    it('予想EPS',`${N(c.eps_forecast,2)}<span class="mut">（${E(c.earnings_date||'—')} の決算${c.period?'・'+E(c.period):''}）</span>`),
    it('信用倍率',c.margin_ratio==null?'—':`${N(c.margin_ratio,2)}倍<span class="mut">（${E(c.margin_date)}）</span>`),
    it('次の決算',c.next_earnings?`${E(c.next_earnings)}（あと${c.days_to_earnings}日）`:'—'),
    it('52週の高値・安値',`${N(c.high_52w,0)}・${N(c.low_52w,0)}`)].join('')+'</div>';
  if(c.tags&&c.tags.length)h+=`<div style="font-size:12px;margin-top:2px"><span class="mut">テーマ</span> ${c.tags.map(E).join('・')}</div>`;
  if(c.error)h+=`<div class="mut" style="font-size:12px">${E(c.error)}</div>`;
  const ds=c.disclosures||[];
  h+=`<div style="margin-top:6px;font-weight:700;font-size:13px">それまでの適時開示 <span class="mut" style="font-weight:400">${ds.length?`新しい順${c.recent_disclosures?`。直近1週間に ${c.recent_disclosures}件`:''}`:'ありません'}</span></div>`;
  h+=ds.map(d=>`<div style="font-size:12.5px;border-top:1px solid var(--line);padding:3px 0;white-space:normal">${E(d.day)} ${E(d.time||'')} ${d.category?`<span class="mut">【${E(d.category)}】</span>`:''}${d.url?`<a href="${E(d.url)}" target="_blank" rel="noopener">${E(d.title)}</a>`:E(d.title)}`+
    (d.verdict?`　<b class="${VC[d.verdict]||''}">AI：${E(d.verdict)}（${E(d.score)}/5）</b> <span class="mut">${E(d.point||'')}${d.per_new!=null?`　予想PER ${N(d.per_now,1)}→${N(d.per_new,1)}倍`:''}</span>`:'')+'</div>').join('');
  return h+'</div>'}
