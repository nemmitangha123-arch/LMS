// Live password strength checker and requirements UI
(function(){
    function hasUpper(s){ return /[A-Z]/.test(s); }
    function hasLower(s){ return /[a-z]/.test(s); }
    function hasNumber(s){ return /[0-9]/.test(s); }
    function hasSpecial(s){ return /[!@#$%^&*()_+\-=[\]{}|;:,.<>?]/.test(s); }
    function hasLength(s){ return s && s.length >= 8; }

    function strengthFrom(flags){
        var count = 0; for(var k in flags) if(flags[k]) count++;
        if(count < 3) return {label: 'Weak', cls: 'bg-danger', value:33};
        if(count < 5) return {label: 'Medium', cls: 'bg-warning', value:66};
        return {label: 'Strong', cls: 'bg-success', value:100};
    }

    function updatePasswordUI(container, pwd){
        var reqs = {
            length: hasLength(pwd),
            uppercase: hasUpper(pwd),
            lowercase: hasLower(pwd),
            number: hasNumber(pwd),
            special_char: hasSpecial(pwd)
        };
        Object.keys(reqs).forEach(function(k){
            var el = container.querySelector('.pw-req-' + k);
            if(!el) return;
            if(reqs[k]){
                el.classList.remove('text-muted');
                el.classList.add('text-success');
                el.querySelector('.pw-req-icon').textContent = '✓';
            } else {
                el.classList.remove('text-success');
                el.classList.add('text-muted');
                el.querySelector('.pw-req-icon').textContent = '✕';
            }
        });
        var st = strengthFrom(reqs);
        var meter = container.querySelector('.pw-strength-meter');
        var label = container.querySelector('.pw-strength-label');
        if(meter){
            meter.style.width = st.value + '%';
            meter.className = 'progress-bar pw-strength-meter ' + st.cls;
            meter.setAttribute('aria-valuenow', st.value);
        }
        if(label) label.textContent = st.label;
    }

    function attachToForm(formSelector){
        var form = document.querySelector(formSelector);
        if(!form) return;
        var pwd = form.querySelector('input[name="password"]');
        var container = form.querySelector('.password-requirements-container');
        if(!pwd || !container) return;
        function handler(){ updatePasswordUI(container, pwd.value); }
        pwd.addEventListener('input', handler);
        // initialize
        handler();
    }

    document.addEventListener('DOMContentLoaded', function(){
        attachToForm('form[action="' + window.location.pathname + '"]');
        // also try common auth routes
        attachToForm('form[action="/auth/register"]');
        attachToForm('form[action^="/auth/reset-password"]');
    });
})();
