"""One made-up file of every advertised kind, each with its own sentinel phrase."""
import io, json, sys, zipfile
from pathlib import Path
import docx, pptx, openpyxl
from PIL import Image, ImageDraw, ImageFont
out=Path(sys.argv[1]); S={}
def put(kind,name,data,phrase,typ,folder):
    p=out/kind/name; p.parent.mkdir(parents=True,exist_ok=True)
    p.write_bytes(data if isinstance(data,bytes) else data.encode()); S[kind]=dict(type=typ,phrase=phrase,folder=folder,name=name)
def words(k): return f"The {k} lantern hung over the quiet orchard while we talked about rain."
def para(k): return f"# Orchard notes {k}\n\n{words(k)}\n\nI wrote this down so that I would remember how the evening felt.\n"
put('md','notes.md',"---\ndate: 2026-11-02\n---\n"+para('markdown'),words('markdown'),'markdown','01-Fragments/')
put('markdown-ext','notes.markdown',para('longmarkdown'),words('longmarkdown'),'markdown','01-Fragments/')
b=io.BytesIO(); d=docx.Document(); d.add_heading('Orchard report',1); d.add_paragraph(words('word')); d.save(b); put('docx','report.docx',b.getvalue(),words('word'),'document','01-Fragments/Documents')
def pdf(text):
    stream=f"BT /F1 12 Tf 60 720 Td ({text}) Tj ET".encode()
    objs=[b"<</Type/Catalog/Pages 2 0 R>>",b"<</Type/Pages/Kids[3 0 R]/Count 1>>",b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Contents 4 0 R/Resources<</Font<</F1 5 0 R>>>>>>",b"<</Length %d>>\nstream\n"%len(stream)+stream+b"\nendstream",b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>"]
    o=b"%PDF-1.4\n"; off=[]
    for i,x in enumerate(objs,1): off.append(len(o)); o+=b"%d 0 obj\n"%i+x+b"\nendobj\n"
    xr=len(o); o+=b"xref\n0 6\n0000000000 65535 f \n"+b"".join(b"%010d 00000 n \n"%q for q in off)+b"trailer<</Size 6/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF"%xr
    return o
put('pdf-text','letter.pdf',pdf(words('printed')),words('printed'),'document','01-Fragments/Documents')
font=ImageFont.truetype('/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf',30) if Path('/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf').exists() else ImageFont.load_default(30)
def img(k):
    im=Image.new('RGB',(1300,300),'white'); dr=ImageDraw.Draw(im); w=words(k).split(); dr.text((40,60),' '.join(w[:7]),fill='black',font=font); dr.text((40,140),' '.join(w[7:]),fill='black',font=font); return im
b=io.BytesIO(); img('scanned').save(b,'PDF',resolution=150); put('pdf-scan','scan.pdf',b.getvalue(),words('scanned'),'document','01-Fragments/Documents')
b=io.BytesIO(); img('firstleaf').save(b,'PDF',resolution=150,save_all=True,append_images=[img('secondleaf')]); put('pdf-scan-2p','scan2.pdf',b.getvalue(),words('secondleaf'),'document','01-Fragments/Documents')
H=lambda k:f"<html><head><title>Orchard {k}</title></head><body><h1>Orchard</h1><p>{words(k)}</p></body></html>"
put('html','page.html',H('webpage'),words('webpage'),'document','01-Fragments/')
put('htm','page.htm',H('oldweb'),words('oldweb'),'document','01-Fragments/')
put('txt','plain.txt',words('plain')+"\nIt stayed lit.\n",words('plain'),'document','01-Fragments/')
put('rtf','note.rtf',r"{\rtf1\ansi{\fonttbl\f0 Helvetica;}\f0\fs24 "+words('richtext')+r"\par}",words('richtext'),'document','01-Fragments/Documents')
wb=openpyxl.Workbook(); ws=wb.active; ws.title='Plants'; [ws.append(r) for r in (['plant','note'],['Quince',words('workbook')])]; w2=wb.create_sheet('Tools'); w2.append(['tool','count']); w2.append(['Spade','secondsheet']); b=io.BytesIO(); wb.save(b)
put('xlsx','garden.xlsx',b.getvalue(),words('workbook'),'spreadsheet','01-Fragments/Data')
put('csv','plants.csv',f'plant,note\nQuince,"{words("comma")}"\n',words('comma'),'spreadsheet','01-Fragments/Data')
k=pptx.Presentation(); s=k.slides.add_slide(k.slide_layouts[1]); s.shapes.title.text='Orchard'; s.placeholders[1].text=words('slides'); b=io.BytesIO(); k.save(b); put('pptx','talk.pptx',b.getvalue(),words('slides'),'presentation','01-Fragments/Decks')
for e,f in dict(png='PNG',jpg='JPEG',jpeg='JPEG',gif='GIF',bmp='BMP',tiff='TIFF',webp='WEBP',tif='TIFF').items():
    b=io.BytesIO(); img(e+'picture').save(b,f); put(e,'photo.'+e,b.getvalue(),words(e+'picture'),'image','01-Fragments/Images')
code={'py':f'"""Orchard. {words("python")}"""\n\ndef lantern():\n    """Light it."""\n    return 1\n','ts':f'/** {words("typescript")} */\nexport function lantern(): number {{ return 1 }}\n','go':f'// {words("golang")}\npackage orchard\nfunc Lantern() int {{ return 1 }}\n'}
for e,k in (('py','python'),('ts','typescript'),('go','golang')): put('code-'+e,'lantern.'+e,code[e],words(k),'code','01-Fragments/Technical')
put('code-readme','README.md',para('readme'),words('readme'),'code','01-Fragments/')
for e in ('log','text','org','rst','xyz'): put('generic-'+e,'stream.'+e,words(e+'file')+'\nIt stayed lit.\n',words(e+'file'),'generic','01-Fragments/')
def z(m):
    b=io.BytesIO(); 
    with zipfile.ZipFile(b,'w') as f:
        for n,c in m.items(): f.writestr(n,c)
    return b.getvalue()
T=1790000000
def gpt(k):
    n=lambda i,r,t,p,c:{ "id":i,"parent":p,"children":c,"message":None if r is None else {"id":i,"author":{"role":r},"create_time":T,"content":{"content_type":"text","parts":[t]}}}
    return json.dumps([{"title":"Orchard talk","create_time":T,"update_time":T,"conversation_id":"c1","id":"c1","current_node":"c","mapping":{"a":n("a",None,"",None,["b"]),"b":n("b","user",words(k),"a",["c"]),"c":n("c","assistant","That sounds like a good evening to keep.","b",[])}}])
put('chatgpt-zip','chatgpt.zip',z({'conversations.json':gpt('chatzip')}),words('chatzip'),'chatgpt','01-Fragments/Conversations')
put('chatgpt-json','conversations.json',gpt('chatjson'),words('chatjson'),'chatgpt','01-Fragments/Conversations')
def cla(k): return json.dumps([{"uuid":"u1","name":"Orchard","created_at":"2026-10-01T10:00:00Z","updated_at":"2026-10-01T10:05:00Z","account":{"uuid":"a"},"chat_messages":[{"uuid":"m1","sender":"human","text":words(k),"content":[{"type":"text","text":words(k)}],"created_at":"2026-10-01T10:00:00Z","updated_at":"2026-10-01T10:00:00Z","attachments":[],"files":[]},{"uuid":"m2","sender":"assistant","text":"Keep that evening.","content":[{"type":"text","text":"Keep that evening."}],"created_at":"2026-10-01T10:01:00Z","updated_at":"2026-10-01T10:01:00Z","attachments":[],"files":[]}]}])
put('claude-zip','claude.zip',z({'conversations.json':cla('claudezip'),'users.json':'[]','projects.json':'[]'}),words('claudezip'),'claude','01-Fragments/Conversations')
put('claude-json','conversations.json',cla('claudejson'),words('claudejson'),'claude','01-Fragments/Conversations')
def creekclaude(k): return json.dumps({'conversations':[{'uuid':'u1','name':'Orchard','created_at':'2026-10-01T10:00:00Z','messages':[{'role':'human','content':words(k),'created_at':'2026-10-01T10:00:00Z'},{'role':'assistant','content':'Keep that evening.','created_at':'2026-10-01T10:01:00Z'}]}]})
put('claude-creek-shape','conversations.json',creekclaude('claudeold'),words('claudeold'),'claude','01-Fragments/Conversations')
def dce(k): return json.dumps({"guild":{"id":"1","name":"Orchard","iconUrl":""},"channel":{"id":"2","type":"GuildTextChat","categoryId":"3","category":"Text","name":"riverbank","topic":None},"dateRange":{"after":None,"before":None},"exportedAt":"2026-10-02T00:00:00+00:00","messages":[{"id":"10","type":"Default","timestamp":"2026-10-01T10:00:00+00:00","timestampEdited":None,"callEndedTimestamp":None,"isPinned":False,"content":words(k),"author":{"id":"5","name":"ada","discriminator":"0000","nickname":"Ada","isBot":False,"avatarUrl":""},"attachments":[],"embeds":[],"stickers":[],"reactions":[],"mentions":[]}],"messageCount":1})
put('discord-exporter-json','Orchard - riverbank [2].json',dce('exporterjson'),words('exporterjson'),'discord','01-Fragments/Messages')
put('discord-exporter-html','Orchard - riverbank [2].html',f'<!DOCTYPE html><html><head><title>Orchard - riverbank</title></head><body><div class="preamble"><div class="preamble__entry">Orchard</div><div class="preamble__entry">Text / riverbank</div></div><div class="chatlog"><div class="chatlog__message-group"><div id="chatlog__message-container-10" class="chatlog__message-container" data-message-id="10"><div class="chatlog__message"><div class="chatlog__message-primary"><div class="chatlog__header"><span class="chatlog__author" title="ada" data-user-id="5">Ada</span><span class="chatlog__timestamp" title="Thursday, October 1, 2026 10:00 AM">10/1/2026 10:00 AM</span></div><div class="chatlog__content chatlog__markdown"><span class="chatlog__markdown-preserve">{words("exporterhtml")}</span></div></div></div></div></div></div></body></html>',words('exporterhtml'),'discord','01-Fragments/Messages')
pk={'messages/index.json':json.dumps({"200":"riverbank in Orchard"}),'messages/c200/channel.json':json.dumps({"id":"200","type":0,"name":"riverbank","guild":{"id":"1","name":"Orchard"}}),'messages/c200/messages.json':json.dumps([{"ID":10,"Timestamp":"2026-10-01 10:00:00","Contents":words('datapackage'),"Attachments":""}])}
put('discord-package-zip','package.zip',z(pk),words('datapackage'),'discord','01-Fragments/Messages')
post=f"<h2>Orchard</h2><p>{words('newsletter')}</p>"
man="post_id,post_date,is_published,email_sent_at,inbox_sent_at,type,audience,title,subtitle,podcast_url\n171234567.on-lanterns,2026-09-01T10:00:00.000Z,true,,,newsletter,everyone,On lanterns,A small light,\n"
for n,c in pk.items():
    q=out/'discord-package-dir'/n; q.parent.mkdir(parents=True,exist_ok=True); q.write_text(c.replace('datapackage','packagedir'))
S['discord-package-dir']=dict(type='discord',phrase=words('packagedir'),folder='01-Fragments/Messages',name='')
q=out/'substack-dir'; (q/'posts').mkdir(parents=True,exist_ok=True); (q/'posts.csv').write_text(man); (q/'posts/171234567.on-lanterns.html').write_text(post.replace('newsletter','newsletterdir'))
S['substack-dir']=dict(type='substack',phrase=words('newsletterdir'),folder='01-Fragments/Writing/Substack',name='')
put('substack-zip','substack.zip',z({'posts.csv':man,'posts/171234567.on-lanterns.html':post}),words('newsletter'),'substack','01-Fragments/Writing/Substack')
Path(out/'index.json').write_text(json.dumps(S,indent=1)); print(len(S),'kinds')
