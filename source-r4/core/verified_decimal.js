/* Trusted fixed-point kernel: no model code, no I/O, no external dependencies. */
'use strict';
const VerifiedDecimal = (() => {
  const LIMIT=10n**36n;
  const integer = x => { if(typeof x!=='bigint'||x<=-LIMIT||x>=LIMIT) throw Error('integer_bound'); return x; };
  const scaleCheck = s => { if(!Number.isInteger(s)||s<0||s>9) throw Error('scale'); return s; };
  const parseIntString = x => { const m=typeof x==='string'&&/^-?(0|[1-9][0-9]{0,35})$/.exec(x); if(!m||m[0]!==x) throw Error('integer_syntax'); return integer(BigInt(x)); };
  function fixed(text, scale){
    scaleCheck(scale);
    if(typeof text!=='string'||text.length>47) throw Error('decimal_syntax');
    const m=/^(-?)(0|[1-9][0-9]{0,35})(?:\.([0-9]{1,9}))?$/.exec(text);
    if(!m||m[0]!==text) throw Error('decimal_syntax');
    const f=m[3]||''; if(f.length>scale) throw Error('excess_precision');
    return integer((m[1]==='-'?-1n:1n)*BigInt(m[2]+f.padEnd(scale,'0')));
  }
  function render(value,scale){
    integer(value); scaleCheck(scale); const negative=value<0n; const abs=negative?-value:value;
    const p=10n**BigInt(scale); return (negative?'-':'')+(abs/p).toString()+(scale?'.'+(abs%p).toString().padStart(scale,'0'):'');
  }
  function sumProducts(pairs){
    if(!Array.isArray(pairs)||pairs.length>256) throw Error('pair_count');
    let out=0n; for(const pair of pairs){ if(!Array.isArray(pair)||pair.length!==2) throw Error('pair_shape'); out+=integer(pair[0])*integer(pair[1]); } return integer(out);
  }
  function ratio(value,numerator,denominator){
    integer(value);integer(numerator);integer(denominator);if(denominator<=0n)throw Error('denominator');
    const p=value*numerator,a=p<0n?-p:p,q=a/denominator,r=a%denominator;
    return integer((p<0n?-1n:1n)*(q+(2n*r>=denominator?1n:0n)));
  }
  // String-only numeric operands at the JSON boundary avoid lossy JS number parsing.
  function run(request){
    if(!request||typeof request!=='object'||Array.isArray(request)||Object.keys(request).sort().join(',')!=='factor,scale,terms')throw Error('arithmetic_shape');
    const {scale,terms,factor}=request;scaleCheck(scale);
    if(!Array.isArray(terms)||terms.length>256||!Array.isArray(factor)||factor.length!==2)throw Error('arithmetic_shape');
    const pairs=terms.map(pair=>{if(!Array.isArray(pair)||pair.length!==2)throw Error('pair_shape');return [parseIntString(pair[0]),fixed(pair[1],scale)];});
    const units=ratio(sumProducts(pairs),parseIntString(factor[0]),parseIntString(factor[1]));
    return {units:units.toString(),value:render(units,scale)};
  }
  return Object.freeze({fixed,render,sumProducts,ratio,run});
})();
if(typeof module!=='undefined'&&module.exports)module.exports=VerifiedDecimal;
