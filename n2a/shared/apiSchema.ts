import type {Catalog} from './types';

export type JsonSchema={type?:string|string[];description?:string;properties?:Record<string,JsonSchema>;required?:string[];additionalProperties?:boolean;items?:JsonSchema;oneOf?:JsonSchema[];enum?:unknown[];minLength?:number;maxLength?:number;pattern?:string;format?:string;minimum?:number;maximum?:number;exclusiveMinimum?:number;minItems?:number;maxItems?:number;uniqueItems?:boolean;minProperties?:number};
export function schemaType(schema:JsonSchema):string{
  if(schema.oneOf)return 'oneOf';
  return (Array.isArray(schema.type)?schema.type.join(' | '):schema.type)??(schema.enum?'enum':'object');
}
export function schemaConstraints(schema:JsonSchema):string{
  return Object.entries(schema).filter(([key])=>['enum','minimum','maximum','exclusiveMinimum','minLength','maxLength','minItems','maxItems','minProperties','format','pattern','uniqueItems'].includes(key)).map(([key,value])=>`${key}: ${JSON.stringify(value)}`).join(' · ');
}
export function apiGroups(catalog:Catalog[]){
  const groups=new Map<string,{id:string;label:string;items:Catalog[]}>();
  for(const item of catalog){const id=item.group??item.method.split('.')[0];if(!groups.has(id))groups.set(id,{id,label:item.groupLabel??id,items:[]});groups.get(id)!.items.push(item);}
  return [...groups.values()].map(group=>({...group,items:group.items.sort((a,b)=>a.method.localeCompare(b.method))}));
}
export function emptyValue(schema:JsonSchema):unknown{
  if(schema.oneOf)return emptyValue(schema.oneOf[0]);
  if(schema.enum)return schema.enum[0];
  const type=Array.isArray(schema.type)?schema.type.find(value=>value!=='null'):schema.type;
  if(type==='object'||schema.properties)return Object.fromEntries((schema.required??[]).map(key=>[key,emptyValue(schema.properties?.[key]??{})]));
  if(type==='array')return [];
  if(type==='boolean')return false;
  return type==='integer'||type==='number'?(schema.minimum??0):'';
}
export function validateParameters(schema:JsonSchema,value:unknown,path='params'):string[]{
  if(schema.oneOf)return schema.oneOf.filter(choice=>!validateParameters(choice,value,path).length).length===1?[]:[`${path}: oneOf`];
  const errors:string[]=[];
  const types=schema.type?(Array.isArray(schema.type)?schema.type:[schema.type]):[];
  const isObject=value!==null&&typeof value==='object'&&!Array.isArray(value);
  if(types.length&&!types.some(type=>type==='null'?value===null:type==='array'?Array.isArray(value):type==='object'?isObject:type==='integer'?typeof value==='number'&&Number.isInteger(value):typeof value===type))return [`${path}: ${types.join(' | ')}`];
  if(schema.enum&&!schema.enum.some(option=>JSON.stringify(option)===JSON.stringify(value)))errors.push(`${path}: enum`);
  if(typeof value==='number'){
    if(!Number.isFinite(value))errors.push(`${path}: number`);
    if(schema.minimum!==undefined&&value<schema.minimum)errors.push(`${path}: minimum ${schema.minimum}`);
    if(schema.maximum!==undefined&&value>schema.maximum)errors.push(`${path}: maximum ${schema.maximum}`);
    if(schema.exclusiveMinimum!==undefined&&value<=schema.exclusiveMinimum)errors.push(`${path}: > ${schema.exclusiveMinimum}`);
  }
  if(typeof value==='string'){
    if(schema.minLength!==undefined&&[...value].length<schema.minLength)errors.push(`${path}: minLength ${schema.minLength}`);
    if(schema.maxLength!==undefined&&[...value].length>schema.maxLength)errors.push(`${path}: maxLength ${schema.maxLength}`);
    if(schema.pattern&&!new RegExp(schema.pattern).test(value))errors.push(`${path}: pattern ${schema.pattern}`);
    if(schema.format==='date-time'&&!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:\d{2})$/.test(value))errors.push(`${path}: ISO 8601 + timezone`);
    if(schema.format==='date'&&!/^\d{4}-\d{2}-\d{2}$/.test(value))errors.push(`${path}: YYYY-MM-DD`);
  }
  if(Array.isArray(value)){
    if(schema.minItems!==undefined&&value.length<schema.minItems)errors.push(`${path}: minItems ${schema.minItems}`);
    if(schema.maxItems!==undefined&&value.length>schema.maxItems)errors.push(`${path}: maxItems ${schema.maxItems}`);
    if(schema.uniqueItems&&new Set(value.map(item=>JSON.stringify(item))).size!==value.length)errors.push(`${path}: uniqueItems`);
    if(schema.items)value.forEach((item,index)=>errors.push(...validateParameters(schema.items!,item,`${path}[${index}]`)));
  }
  if(isObject){
    const object=value as Record<string,unknown>;
    for(const key of schema.required??[])if(object[key]===undefined)errors.push(`${path}.${key}: required`);
    if(schema.minProperties!==undefined&&Object.keys(object).length<schema.minProperties)errors.push(`${path}: minProperties ${schema.minProperties}`);
    for(const [key,item] of Object.entries(object)){
      if(schema.properties?.[key])errors.push(...validateParameters(schema.properties[key],item,`${path}.${key}`));
      else if(schema.additionalProperties===false)errors.push(`${path}.${key}: unknown field`);
    }
  }
  return errors;
}
