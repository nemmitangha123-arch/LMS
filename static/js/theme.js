function getStoredTheme(){
    try{ return localStorage.getItem('theme'); }catch(e){return null}
}

function setTheme(theme){
    try{ document.documentElement.setAttribute('data-theme', theme); }catch(e){}
    try{ localStorage.setItem('theme', theme); }catch(e){}
    updateToggleIcon(theme);
}

function updateToggleIcon(theme){
    var container = document.getElementById('themeIcon');
    if(!container) return;
    if(theme === 'dark'){
        // sun icon to indicate switch to light
        container.innerHTML = '\n<svg viewBox="0 0 24 24" fill="none" xmlns="http://www.w3.org/2000/svg"><path d="M12 4V2M12 22v-2M4.93 4.93L3.51 3.51M20.49 20.49l-1.42-1.42M2 12H4M20 12h2M4.93 19.07l-1.42 1.42M20.49 3.51l-1.42 1.42" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/><circle cx="12" cy="12" r="3" stroke="currentColor" stroke-width="1.5"/></svg>';
        document.getElementById('themeToggle').setAttribute('title','Switch to Light Mode');
    }else{
        // moon icon to indicate switch to dark
        container.innerHTML = '\n<svg viewBox="0 0 24 24" fill="none" xmlns="http://www.w3.org/2000/svg"><path d="M21 12.79A9 9 0 1111.21 3 7 7 0 0021 12.79z" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/></svg>';
        document.getElementById('themeToggle').setAttribute('title','Switch to Dark Mode');
    }
}

document.addEventListener('DOMContentLoaded', function(){
    var stored = getStoredTheme();
    var initial = stored === 'dark' ? 'dark' : 'light';
    setTheme(initial);

    var btn = document.getElementById('themeToggle');
    if(btn){
        btn.addEventListener('click', function(){
            var cur = document.documentElement.getAttribute('data-theme') === 'dark' ? 'dark' : 'light';
            var next = cur === 'dark' ? 'light' : 'dark';
            setTheme(next);
        });
    }

    var sidebarToggle = document.getElementById('sidebarToggle');
    var sidebarClose = document.getElementById('sidebarClose');
    var backdrop = document.querySelector('.sidebar-backdrop');

    function showSidebar(){
        document.body.classList.add('sidebar-show');
        document.body.classList.remove('sidebar-collapsed');
    }
    function hideSidebar(){
        document.body.classList.remove('sidebar-show');
    }
    function toggleSidebar(){
        if(window.innerWidth >= 992){
            document.body.classList.toggle('sidebar-collapsed');
            document.body.classList.remove('sidebar-show');
        } else {
            document.body.classList.toggle('sidebar-show');
        }
    }

    if(sidebarToggle){
        sidebarToggle.addEventListener('click', function(){
            toggleSidebar();
        });
    }
    if(sidebarClose){
        sidebarClose.addEventListener('click', function(){
            hideSidebar();
        });
    }
    if(backdrop){
        backdrop.addEventListener('click', function(){
            hideSidebar();
        });
    }
});
