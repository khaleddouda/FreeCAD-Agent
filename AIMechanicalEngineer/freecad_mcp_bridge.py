# -*- coding: utf-8 -*-
"""MCP stdio bridge. Standard-library only; forwards tool calls to local FreeCAD."""
import os, sys, json, urllib.request, urllib.error
CONNECTION_FILE=os.path.join(os.environ.get('APPDATA',os.path.expanduser('~')),'FreeCAD','AI_Mechanical_Engineer','connection.json')

def schema(props, required=()):
    return {'type':'object','properties':props,'required':list(required),'additionalProperties':False}
S={'type':'string'}; N={'type':'number'}
TOOLS=[
('get_document_info','Informations sur le document actif.',schema({})),
('list_objects','Liste les objets du document.',schema({})),
('inspect_object','Inspecte validité, volume, surface et dimensions en mm.',schema({'name':S},['name'])),
('inspect_document','Inspecte tous les objets et leurs propriétés géométriques.',schema({})),
('get_freecad_capabilities','Découvre les modules Python FreeCAD disponibles.',schema({})),
('get_workbenches','Liste les ateliers FreeCAD installés.',schema({})),
('get_gui_commands','Liste les commandes GUI disponibles.',schema({})),
('get_execution_history','Retourne l’historique des scripts exécutés.',schema({})),
('get_task_checkpoints','Lit les étapes et preuves de la tâche en cours.',schema({})),
('update_task_checkpoint','Enregistre une étape ; verified exige des verification_id de contrôles MCP réussis.',schema({'step':S,'status':{'type':'string','enum':['pending','running','verified','blocked']},'summary':S,'verification_ids':{'type':'array','items':S}},['step','status','summary'])),
('execute_python','Exécute un script Python dans le processus FreeCAD, dans une transaction annulable.',schema({'code':S,'transaction_label':S},['code'])),
('undo_last_operation','Annule la dernière transaction du document actif.',schema({})),
('redo_last_operation','Rétablit la dernière transaction annulée.',schema({})),
('create_box','Crée un bloc Part, dimensions en mm.',schema({'length':N,'width':N,'height':N,'label':S},['length','width','height'])),
('create_cylinder','Crée un cylindre Part, rayon et hauteur en mm.',schema({'radius':N,'height':N,'label':S},['radius','height'])),
('create_sphere','Crée une sphère Part de rayon en mm.',schema({'radius':N,'label':S},['radius'])),
('create_cone','Crée un cône tronqué Part, rayons et hauteur en mm.',schema({'r1':N,'r2':N,'height':N,'label':S},['r1','r2','height'])),
('boolean_fuse','Union booléenne de deux objets Part.',schema({'first':S,'second':S,'label':S},['first','second'])),
('boolean_cut','Soustraction du second objet au premier.',schema({'first':S,'second':S,'label':S},['first','second'])),
('translate_object','Translation dx,dy,dz en mm.',schema({'name':S,'dx':N,'dy':N,'dz':N},['name'])),
('delete_object','Supprime un objet du document.',schema({'name':S},['name'])),
('recompute','Recalcule le document et détecte les formes invalides.',schema({})),
('save_document','Enregistre le document en FCStd.',schema({'path':S},['path'])),
('export_step','Exporte des objets au format STEP.',schema({'names':{'type':'array','items':S},'path':S},['names','path'])),
('export_stl','Exporte des objets au format STL.',schema({'names':{'type':'array','items':S},'path':S},['names','path']))]

def forward(op,args):
    try:
        with open(CONNECTION_FILE,encoding='utf-8') as f: c=json.load(f)
        data=json.dumps({'operation':op,'arguments':args}).encode('utf-8')
        req=urllib.request.Request('http://%s:%s/call'%(c['host'],c['port']),data=data,method='POST',headers={'Content-Type':'application/json','X-FreeCAD-Token':c['token']})
        with urllib.request.urlopen(req,timeout=None) as r: return json.loads(r.read().decode('utf-8'))
    except FileNotFoundError: return {'ok':False,'error':'FreeCAD fermé ou atelier non activé.'}
    except urllib.error.URLError as e: return {'ok':False,'error':'Connexion FreeCAD impossible: '+str(e)}
    except Exception as e: return {'ok':False,'error':str(e)}

def send(m): sys.stdout.write(json.dumps(m,ensure_ascii=False)+'\n'); sys.stdout.flush()
def handle(m):
    method=m.get('method'); mid=m.get('id'); p=m.get('params',{})
    if method in ('notifications/initialized','notifications/cancelled'): return
    if method=='initialize':
        send({'jsonrpc':'2.0','id':mid,'result':{'protocolVersion':p.get('protocolVersion','2024-11-05'),'capabilities':{'tools':{}},'serverInfo':{'name':'freecad-local-mcp','version':'2.0.0'}}}); return
    if method=='ping': send({'jsonrpc':'2.0','id':mid,'result':{}}); return
    if method=='tools/list':
        send({'jsonrpc':'2.0','id':mid,'result':{'tools':[{'name':n,'description':d,'inputSchema':s} for n,d,s in TOOLS]}}); return
    if method=='tools/call':
        n=p.get('name',''); args=p.get('arguments') or {}
        known={x[0] for x in TOOLS}; result=forward(n,args) if n in known else {'ok':False,'error':'Outil inconnu: '+n}
        send({'jsonrpc':'2.0','id':mid,'result':{'content':[{'type':'text','text':json.dumps(result,ensure_ascii=False,indent=2)}],'isError':not bool(result.get('ok'))}}); return
    if mid is not None: send({'jsonrpc':'2.0','id':mid,'error':{'code':-32601,'message':'Method not found: '+str(method)}})

def main():
    for line in sys.stdin:
        if not line.strip(): continue
        try: handle(json.loads(line))
        except Exception as e: send({'jsonrpc':'2.0','id':None,'error':{'code':-32603,'message':str(e)}})
if __name__=='__main__': main()
