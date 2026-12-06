from core.genie_worker import GenieWorker
import json
html="""<!doctype html><html><head><title>Benign test</title></head><body>
<h1>Benign test</h1><input id="name" type="text"><button id="add" type="button">Add</button><div id="list"></div>
<script>
document.getElementById('add').addEventListener('click', function(){
var name=document.getElementById('name').value; try { localStorage.setItem('sample',name); } catch(err) {}
var item=document.createElement('p'); item.textContent=name;
document.getElementById('list').appendChild(item);
});
</script></body></html>"""
w=object.__new__(GenieWorker)
print(json.dumps(w._test_app_fallback_dom(html,"Benign test"),sort_keys=True))
