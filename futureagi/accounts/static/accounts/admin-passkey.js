(() => {
    const form = document.getElementById('admin-factor-form');
    const button = document.getElementById('admin-passkey');
    const error = document.getElementById('admin-passkey-error');
    const decode = (data) => Uint8Array.from(atob(data.replace(/-/g, '+').replace(/_/g, '/')), c => c.charCodeAt(0));
    const encode = (data) => btoa(String.fromCharCode(...new Uint8Array(data)))
        .replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');

    function fields(method) {
        return {
            method,
            csrfmiddlewaretoken: form.elements.csrfmiddlewaretoken.value,
            next: form.elements.next.value,
        };
    }

    button.addEventListener('click', async () => {
        button.disabled = true;
        error.hidden = true;
        try {
            if (!window.PublicKeyCredential) throw new Error('WebAuthn unavailable');
            const response = await fetch(form.action, {
                method: 'POST',
                body: new URLSearchParams(fields('passkey-options')),
            });
            if (!response.ok || response.redirected) throw new Error('Challenge unavailable');
            const options = await response.json();
            options.challenge = decode(options.challenge);
            for (const credential of options.allowCredentials ?? []) credential.id = decode(credential.id);
            const assertion = await navigator.credentials.get({ publicKey: options });
            const proof = {
                id: assertion.id,
                rawId: encode(assertion.rawId),
                type: assertion.type,
                response: {
                    clientDataJSON: encode(assertion.response.clientDataJSON),
                    authenticatorData: encode(assertion.response.authenticatorData),
                    signature: encode(assertion.response.signature),
                    userHandle: assertion.response.userHandle ? encode(assertion.response.userHandle) : null,
                },
            };
            const submit = document.createElement('form');
            submit.method = 'post';
            submit.action = form.action;
            for (const [name, value] of Object.entries({ ...fields('passkey'), credential: JSON.stringify(proof) })) {
                const input = document.createElement('input');
                input.type = 'hidden';
                input.name = name;
                input.value = value;
                submit.append(input);
            }
            document.body.append(submit);
            submit.submit();
        } catch {
            error.textContent = 'Unable to verify with a passkey. Try again or use another enrolled factor.';
            error.hidden = false;
            button.disabled = false;
        }
    });
})();
