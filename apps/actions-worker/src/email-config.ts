// One deployment domain determines both the native binding and runtime sender.
export function senderForDomain(domain: unknown): string {
 if(typeof domain!=='string'||domain.length>239||domain!==domain.trim()||domain!==domain.toLowerCase()||
    !/^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?$/.test(domain))
  throw Error('EMAIL_DOMAIN must be a lowercase DNS domain without a scheme, port or trailing dot');
 return 'actions@notify.'+domain;
}
export function isEmailSender(sender: unknown): sender is string {
 if(typeof sender!=='string'||!sender.startsWith('actions@notify.'))return false;
 try{return senderForDomain(sender.slice('actions@notify.'.length))===sender;}catch{return false;}
}
