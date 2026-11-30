function getStoredTheme(){
    try{ return localStorage.getItem('theme'); }catch(e){return null}
}

function setTheme(theme){
    try{
        // data-theme drives the LMS tokens; data-bs-theme drives Bootstrap's own components.
        document.documentElement.setAttribute('data-theme', theme);
        document.documentElement.setAttribute('data-bs-theme', theme);
    }catch(e){}
    try{ localStorage.setItem('theme', theme); }catch(e){}
    updateToggleIcon(theme);
}

function updateToggleIcon(theme){
    var container = document.getElementById('themeIcon');
    var button = document.getElementById('themeToggle');
    if(!container) return;
    if(theme === 'dark'){
        // sun icon to indicate switch to light
        container.innerHTML = '\n<svg viewBox="0 0 24 24" fill="none" xmlns="http://www.w3.org/2000/svg" aria-hidden="true"><path d="M12 4V2M12 22v-2M4.93 4.93L3.51 3.51M20.49 20.49l-1.42-1.42M2 12H4M20 12h2M4.93 19.07l-1.42 1.42M20.49 3.51l-1.42 1.42" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/><circle cx="12" cy="12" r="3" stroke="currentColor" stroke-width="1.5"/></svg>';
        if(button){ button.setAttribute('title','Switch to Light Mode'); button.setAttribute('aria-label','Switch to light mode'); }
    }else{
        // moon icon to indicate switch to dark
        container.innerHTML = '\n<svg viewBox="0 0 24 24" fill="none" xmlns="http://www.w3.org/2000/svg" aria-hidden="true"><path d="M21 12.79A9 9 0 1111.21 3 7 7 0 0021 12.79z" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/></svg>';
        if(button){ button.setAttribute('title','Switch to Dark Mode'); button.setAttribute('aria-label','Switch to dark mode'); }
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

    function isDesktop(){ return window.innerWidth >= 992; }
    function syncSidebarState(){
        if(!sidebarToggle) return;
        var open = isDesktop()
            ? !document.body.classList.contains('sidebar-collapsed')
            : document.body.classList.contains('sidebar-show');
        sidebarToggle.setAttribute('aria-expanded', open ? 'true' : 'false');
    }
    function hideSidebar(){
        document.body.classList.remove('sidebar-show');
        syncSidebarState();
    }
    function toggleSidebar(){
        if(isDesktop()){
            document.body.classList.toggle('sidebar-collapsed');
            document.body.classList.remove('sidebar-show');
        } else {
            document.body.classList.toggle('sidebar-show');
        }
        syncSidebarState();
    }

    if(sidebarToggle){
        sidebarToggle.addEventListener('click', toggleSidebar);
        syncSidebarState();
        window.addEventListener('resize', syncSidebarState);
    }
    if(sidebarClose){ sidebarClose.addEventListener('click', hideSidebar); }
    if(backdrop){ backdrop.addEventListener('click', hideSidebar); }
    document.addEventListener('keydown', function(event){
        if(event.key === 'Escape' && document.body.classList.contains('sidebar-show')){
            hideSidebar();
            if(sidebarToggle){ sidebarToggle.focus(); }
        }
    });

    // Screen readers: mark the active navigation link as the current page.
    document.querySelectorAll('.sidebar-link.active[href]').forEach(function(link){
        link.setAttribute('aria-current', 'page');
    });

    // Submission feedback + double-submit guard for POST forms.
    // Buttons are never disabled (a disabled submitter drops its name/value from the
    // request); a repeat submit is simply cancelled while the first one is in flight.
    document.addEventListener('submit', function(event){
        var form = event.target;
        if(event.defaultPrevented || !(form instanceof HTMLFormElement)) return;
        if((form.getAttribute('method') || 'get').toLowerCase() !== 'post') return;
        if(form.hasAttribute('data-no-loading') || form.target === '_blank') return;

        if(form.dataset.submitting === 'true'){
            event.preventDefault();
            return;
        }
        form.dataset.submitting = 'true';

        var submitter = event.submitter || form.querySelector('button[type="submit"], button:not([type])');
        if(submitter && submitter.tagName === 'BUTTON' && !submitter.hasAttribute('data-no-loading')){
            submitter.classList.add('is-loading');
            submitter.setAttribute('aria-busy', 'true');
            var spinner = document.createElement('span');
            spinner.className = 'spinner-border spinner-border-sm me-1';
            spinner.setAttribute('aria-hidden', 'true');
            submitter.insertBefore(spinner, submitter.firstChild);
        }

        // Safety net for responses that do not navigate (e.g. file downloads).
        window.setTimeout(function(){ resetForm(form); }, 8000);
    });

    function resetForm(form){
        delete form.dataset.submitting;
        form.querySelectorAll('.is-loading').forEach(function(button){
            button.classList.remove('is-loading');
            button.removeAttribute('aria-busy');
            var spinner = button.querySelector('.spinner-border');
            if(spinner){ spinner.remove(); }
        });
    }
    // Returning with the back button restores the page from cache: clear loading states.
    window.addEventListener('pageshow', function(){
        document.querySelectorAll('form[data-submitting]').forEach(resetForm);
    });
});
